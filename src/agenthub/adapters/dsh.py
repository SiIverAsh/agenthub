"""Read-only adapter for DeepSeek Harness (DSH) local zstd-compressed session logs."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from agenthub.adapters.base import (
    BaseAdapter,
    ScannedSession,
    derive_title,
    infer_effective_cwd,
)
from agenthub.models import TranscriptTurn

_DSH_VER_RE = re.compile(r"session\.v(\d+)\.", re.IGNORECASE)
_ZSTD_WARNED = False


def _version_sort_key(path: Path) -> tuple[int, str]:
    m = _DSH_VER_RE.search(path.name)
    return (int(m.group(1)) if m else -1, path.name)


def _decompress_zstd(data: bytes) -> bytes:
    """Decompress zstd bytes using stdlib (Python 3.14+), zstandard package, or zstd CLI."""
    global _ZSTD_WARNED
    try:
        from compression import zstd  # type: ignore[import-not-found]

        return zstd.decompress(data)
    except ImportError:
        pass

    try:
        import zstandard  # type: ignore[import-not-found]

        dctx = zstandard.ZstdDecompressor()
        with dctx.stream_reader(data) as reader:
            return reader.read()
    except ImportError:
        pass

    try:
        proc = subprocess.run(
            ["zstd", "-dc"],
            input=data,
            capture_output=True,
            timeout=30.0,
            check=True,
        )
        return proc.stdout
    except FileNotFoundError:
        if not _ZSTD_WARNED:
            _ZSTD_WARNED = True
            print(
                "[warn] Unable to decompress .zstd DSH session logs: install `zstandard` or `zstd` CLI.",
                file=sys.stderr,
            )
        raise


def _epoch_ms_to_iso(raw: object) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if "T" in s:
            return s
        try:
            ms = int(s)
        except ValueError:
            return None
    elif isinstance(raw, (int, float)):
        ms = int(raw)
    else:
        return None

    # Heuristic: values > 1e11 are epoch milliseconds; otherwise epoch seconds
    secs = ms / 1000.0 if ms > 100_000_000_000 else float(ms)
    try:
        return (
            datetime.fromtimestamp(secs, tz=timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
    except (OverflowError, OSError, ValueError):
        return None


def _extract_dsh_blocks(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str) and blk.strip():
                parts.append(blk.strip())
            elif isinstance(blk, dict):
                btype = blk.get("type")
                if btype in ("thinking", "reasoning", "tool_use", "tool_result"):
                    continue
                txt = blk.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        return "\n".join(parts).strip()
    return ""


class DshAdapter(BaseAdapter):
    """Scans DeepSeek Harness (~/.dsh/sessions/**/session.v*.jsonl.zstd or *.jsonl)."""

    name = "deepseek"

    def __init__(self, sessions_dir: Path | None = None) -> None:
        self.sessions_dir = (sessions_dir or Path.home() / ".dsh" / "sessions").expanduser()

    def scan(
        self,
        project_filter: Path | None = None,
        limit: int | None = None,
    ) -> list[ScannedSession]:
        if not self.sessions_dir.exists():
            return []

        filter_resolved = project_filter.expanduser().resolve() if project_filter else None

        # Find latest session file inside each session directory
        candidates: list[Path] = []
        for session_dir in self.sessions_dir.glob("*/*"):
            if not session_dir.is_dir():
                continue
            zst_files = sorted(
                session_dir.glob("session.v*.jsonl.zstd"),
                key=_version_sort_key,
                reverse=True,
            )
            if zst_files:
                candidates.append(zst_files[0])
                continue
            plain_files = sorted(session_dir.glob("session*.jsonl"), reverse=True)
            if plain_files:
                candidates.append(plain_files[0])

        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)

        sessions: list[ScannedSession] = []
        for sf in candidates:
            parsed = self._parse_session_file(sf)
            if not parsed or not parsed.turns:
                continue
            if filter_resolved:
                if not parsed.cwd:
                    continue
                try:
                    cwd_res = Path(parsed.cwd).expanduser().resolve()
                except OSError:
                    continue
                if cwd_res != filter_resolved and filter_resolved not in cwd_res.parents:
                    continue
            sessions.append(parsed)
            if limit and len(sessions) >= limit:
                break

        return sessions

    def _parse_session_file(self, path: Path) -> ScannedSession | None:
        try:
            raw_bytes = path.read_bytes()
            if path.suffix == ".zstd" or path.name.endswith(".zstd"):
                text = _decompress_zstd(raw_bytes).decode("utf-8", errors="replace")
            else:
                text = raw_bytes.decode("utf-8", errors="replace")
        except Exception:
            return None

        session_id = path.parent.name
        if session_id.startswith("session-"):
            session_id = session_id[len("session-") :]
        cwd: str | None = None
        title: str | None = None
        model: str | None = None
        started_at: str | None = None
        ended_at: str | None = None
        turns: list[TranscriptTurn] = []
        files: list[str] = []
        seen_files: set[str] = set()

        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue

            rtype = rec.get("type")
            data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
            ts = _epoch_ms_to_iso(rec.get("time") or rec.get("createdAt"))
            if ts:
                if started_at is None:
                    started_at = ts
                ended_at = ts

            if rtype == "session":
                if isinstance(rec.get("id"), str) and rec["id"]:
                    session_id = rec["id"]
                if isinstance(rec.get("cwd"), str) and rec["cwd"]:
                    cwd = rec["cwd"]
                created_iso = _epoch_ms_to_iso(rec.get("createdAt"))
                if created_iso:
                    started_at = created_iso
                    ended_at = ended_at or created_iso

            elif rtype == "session/title":
                tval = data.get("title")
                if isinstance(tval, str) and tval.strip():
                    title = tval.strip()

            elif rtype == "request/context":
                mval = data.get("model")
                if isinstance(mval, str) and mval.strip():
                    model = mval.strip()

            elif rtype == "user/message":
                src = data.get("source")
                # Strictly include actual human user turns; skip agent-instructions / runtime-context / skill-catalog / hindsight
                if isinstance(src, dict) and src.get("kind") != "user":
                    continue
                msg_text = _extract_dsh_blocks(data.get("content"))
                if msg_text:
                    turns.append(TranscriptTurn(role="user", text=msg_text, timestamp=ts))

            elif rtype == "assistant/message":
                msg = data.get("message")
                if isinstance(msg, dict):
                    msg_text = _extract_dsh_blocks(msg.get("content"))
                    if msg_text:
                        turns.append(
                            TranscriptTurn(role="agent", text=msg_text, timestamp=ts, model=model)
                        )

            elif rtype == "tool/call":
                args = data.get("arguments")
                if isinstance(args, str) and args.lstrip().startswith("{"):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = None
                if isinstance(args, dict):
                    for key in ("path", "file_path", "filePath", "target_file", "targetPath"):
                        val = args.get(key)
                        if isinstance(val, str) and val.strip():
                            rel = val.strip()
                            if cwd and rel.startswith(cwd + "/"):
                                rel = rel[len(cwd) + 1 :]
                            if rel and rel not in seen_files and len(rel) < 200:
                                seen_files.add(rel)
                                files.append(rel)

        if not turns:
            return None

        effective_cwd = infer_effective_cwd(cwd, files)
        return ScannedSession(
            agent="deepseek",
            source_session_id=session_id,
            title=title or derive_title(turns, f"dsh-{session_id[:8]}"),
            turns=turns,
            cwd=effective_cwd,
            files=files[:40],
            started_at=started_at,
            ended_at=ended_at,
            status="done",
        )
