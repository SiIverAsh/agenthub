"""Generic Markdown / JSON / JSONL importer for DeepSeek, ChatGPT, and custom exports."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from agenthub.adapters.base import ScannedSession, derive_title
from agenthub.models import TranscriptTurn

_MD_ROLE_HEADING_RE = re.compile(
    r"^(?:(?:#{1,4}\s+)|\*\*|)(User|Human|Prompt|You|Assistant|DeepSeek|AI|Model|Agent|Claude|GPT|Gemini|Grok)(?:\*\*)?\s*(?::\s*(.*)|$)",
    re.IGNORECASE,
)


def _mtime_iso(path: Path) -> str:
    return (
        datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _normalize_role(raw: str) -> str:
    low = raw.strip().lower()
    if low in ("user", "human", "prompt", "you"):
        return "user"
    return "agent"


def _parse_markdown(path: Path, agent: str, title_override: str | None) -> list[ScannedSession]:
    text = path.read_text(encoding="utf-8", errors="replace")
    turns: list[TranscriptTurn] = []
    cur_role: str | None = None
    buf: list[str] = []

    def _flush() -> None:
        nonlocal buf
        joined = "\n".join(buf).strip()
        if cur_role and joined:
            turns.append(TranscriptTurn(role=cur_role, text=joined))
        buf = []

    for line in text.splitlines():
        stripped = line.strip()
        m = _MD_ROLE_HEADING_RE.match(stripped)
        # Bare word without markdown marker must include a colon (e.g. "User: hi")
        has_marker = stripped.startswith(("#", "**")) or ":" in stripped
        if m and has_marker:
            _flush()
            cur_role = _normalize_role(m.group(1))
            inline_text = (m.group(2) or "").strip()
            if inline_text:
                buf.append(inline_text)
        else:
            buf.append(line)
    _flush()

    if not turns and text.strip():
        turns = [TranscriptTurn(role="agent", text=text.strip())]

    ts = _mtime_iso(path)
    sid = f"file_{hashlib.sha256(str(path.resolve()).encode('utf-8')).hexdigest()[:12]}"
    return [
        ScannedSession(
            agent=agent,
            source_session_id=sid,
            title=title_override or derive_title(turns, path.stem),
            turns=turns,
            started_at=ts,
            ended_at=ts,
        )
    ]


def _parse_json_conversation(obj: dict, fallback_id: str, agent: str, default_ts: str) -> ScannedSession | None:
    sid = str(obj.get("id") or obj.get("session_id") or fallback_id)
    title = str(obj.get("title") or "").strip()
    turns: list[TranscriptTurn] = []

    # Format 1: standard {"messages": [{"role": ..., "content": ...}]}
    msgs = obj.get("messages") or obj.get("transcript")
    if isinstance(msgs, list):
        for m in msgs:
            if not isinstance(m, dict):
                continue
            role = _normalize_role(str(m.get("role", "agent")))
            content = m.get("content") or m.get("text") or ""
            if isinstance(content, list):
                content = "\n".join(str(x.get("text", x) if isinstance(x, dict) else x) for x in content)
            if isinstance(content, str) and content.strip():
                turns.append(
                    TranscriptTurn(
                        role=role,
                        text=content.strip(),
                        timestamp=m.get("timestamp") if isinstance(m.get("timestamp"), str) else None,
                    )
                )

    # Format 2: ChatGPT / DeepSeek mapping tree {"mapping": {id: {"message": ...}}}
    if not turns and isinstance(obj.get("mapping"), dict):
        mapping: dict = obj["mapping"]
        ordered_nodes: list[dict] = []

        # Prefer walking backwards from current_node to extract the exact active branch
        current_node_id = obj.get("current_node")
        if isinstance(current_node_id, str) and current_node_id in mapping:
            seen_ids: set[str] = set()
            cur_id: str | None = current_node_id
            while cur_id and cur_id not in seen_ids and cur_id in mapping:
                seen_ids.add(cur_id)
                node = mapping[cur_id]
                if isinstance(node, dict):
                    ordered_nodes.append(node)
                    parent_val = node.get("parent")
                    cur_id = parent_val if isinstance(parent_val, str) else None
                else:
                    break
            ordered_nodes.reverse()
        else:
            # Fallback: sort by message create_time (preserving original order for ties)
            indexed = [(idx, n) for idx, n in enumerate(mapping.values()) if isinstance(n, dict)]

            def _node_sort_key(pair: tuple[int, dict]) -> tuple[float, int]:
                idx, node = pair
                msg = node.get("message")
                ct = msg.get("create_time") if isinstance(msg, dict) else None
                return (float(ct) if isinstance(ct, (int, float)) else float("inf"), idx)

            ordered_nodes = [n for _, n in sorted(indexed, key=_node_sort_key)]

        for node in ordered_nodes:
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue
            author = msg.get("author") or {}
            role_raw = str(author.get("role") or msg.get("role") or "")
            if role_raw not in ("user", "assistant"):
                continue
            content_obj = msg.get("content")
            if isinstance(content_obj, dict) and isinstance(content_obj.get("parts"), list):
                txt = "\n".join(str(p) for p in content_obj["parts"] if isinstance(p, str)).strip()
            elif isinstance(content_obj, str):
                txt = content_obj.strip()
            else:
                txt = ""
            if txt:
                turns.append(TranscriptTurn(role=_normalize_role(role_raw), text=txt))

    if not turns:
        return None

    return ScannedSession(
        agent=agent,
        source_session_id=sid,
        title=title or derive_title(turns, sid[:12]),
        turns=turns,
        started_at=str(obj.get("started_at") or default_ts),
        ended_at=str(obj.get("ended_at") or default_ts),
    )


def load_generic_file(
    file_path: Path | str,
    agent: str = "deepseek",
    title_override: str | None = None,
) -> list[ScannedSession]:
    """Load one or more sessions from a Markdown, JSON, or JSONL file."""
    path = Path(file_path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")

    ts = _mtime_iso(path)
    suffix = path.suffix.lower()

    if suffix in (".md", ".markdown", ".txt"):
        return _parse_markdown(path, agent=agent, title_override=title_override)

    if suffix == ".jsonl":
        turns: list[TranscriptTurn] = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            role = _normalize_role(str(rec.get("role", "agent")))
            text = str(rec.get("content") or rec.get("text") or "").strip()
            if text:
                turns.append(TranscriptTurn(role=role, text=text))
        if not turns:
            return []
        sid = f"jsonl_{hashlib.sha256(str(path).encode('utf-8')).hexdigest()[:12]}"
        return [
            ScannedSession(
                agent=agent,
                source_session_id=sid,
                title=title_override or derive_title(turns, path.stem),
                turns=turns,
                started_at=ts,
                ended_at=ts,
            )
        ]

    # Default: JSON
    raw = json.loads(path.read_text(encoding="utf-8"))
    sessions: list[ScannedSession] = []
    if isinstance(raw, list):
        for idx, item in enumerate(raw):
            if isinstance(item, dict):
                parsed = _parse_json_conversation(item, f"{path.stem}_{idx}", agent, ts)
                if parsed:
                    if title_override and len(raw) == 1:
                        parsed.title = title_override
                    sessions.append(parsed)
    elif isinstance(raw, dict):
        parsed = _parse_json_conversation(raw, path.stem, agent, ts)
        if parsed:
            if title_override:
                parsed.title = title_override
            sessions.append(parsed)
    return sessions
