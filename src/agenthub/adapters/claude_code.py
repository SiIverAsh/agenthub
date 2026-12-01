"""Read-only adapter for local Claude Code session JSONL files."""

from __future__ import annotations

import json
from pathlib import Path

from agenthub.adapters.base import BaseAdapter, ScannedSession, derive_title, infer_effective_cwd
from agenthub.models import TranscriptTurn

_CLAUDE_META_PREFIXES = (
    "<local-command-caveat>",
    "<command-name>",
    "<local-command-stdout>",
    "<system-reminder>",
)


def _is_claude_meta_text(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(p) for p in _CLAUDE_META_PREFIXES)


def _extract_claude_text(content: object) -> tuple[str, list[str]]:
    files: list[str] = []
    if isinstance(content, str):
        return content.strip(), files
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"].strip())
                elif btype == "tool_use":
                    inp = block.get("input")
                    if isinstance(inp, dict):
                        for k in ("file_path", "path"):
                            v = inp.get(k)
                            if isinstance(v, str) and v.strip():
                                files.append(v.strip())
        return "\n".join(p for p in parts if p).strip(), files
    return "", files


class ClaudeCodeAdapter(BaseAdapter):
    name = "claude-code"

    def __init__(self, projects_dir: Path | None = None) -> None:
        self.projects_dir = (projects_dir or Path.home() / ".claude" / "projects").expanduser()

    def scan(
        self,
        project_filter: Path | None = None,
        limit: int | None = None,
    ) -> list[ScannedSession]:
        if not self.projects_dir.exists():
            return []

        filter_resolved = project_filter.expanduser().resolve() if project_filter else None
        jsonl_files = sorted(
            self.projects_dir.rglob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )

        sessions: list[ScannedSession] = []
        for jf in jsonl_files:
            parsed = self._parse_file(jf)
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

    def scan_single(
        self,
        session_id: str,
        transcript_path: Path | str | None = None,
        cwd_hint: str | None = None,
    ) -> ScannedSession | None:
        """Fast single-session parser for Claude Code hook-driven incremental push."""
        target: Path | None = Path(transcript_path).expanduser() if transcript_path else None
        if target is None or not target.exists():
            target = None
            if self.projects_dir.exists():
                for cand in self.projects_dir.rglob(f"{session_id}.jsonl"):
                    target = cand
                    break
        if target is None or not target.exists():
            return None
        parsed = self._parse_file(target)
        if not parsed or not parsed.turns:
            return None
        if cwd_hint and not parsed.cwd:
            parsed.cwd = cwd_hint.strip()
        return parsed

    def _parse_file(self, jsonl_path: Path) -> ScannedSession | None:
        is_subagent_file = "subagents" in jsonl_path.parts
        session_id = jsonl_path.stem
        parent_refs: list[str] = []
        cwd: str | None = None
        branch: str | None = None
        started_at: str | None = None
        ended_at: str | None = None
        turns: list[TranscriptTurn] = []
        files: list[str] = []
        seen_files: set[str] = set()

        try:
            lines = jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None

        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue

            if isinstance(rec.get("sessionId"), str) and rec["sessionId"]:
                rec_sid = rec["sessionId"]
                if is_subagent_file:
                    # Keep subagent session_id distinct so it never overwrites the parent session
                    session_id = f"{rec_sid}:{jsonl_path.stem}"
                    if rec_sid not in parent_refs:
                        parent_refs.append(rec_sid)
                else:
                    session_id = rec_sid
            if isinstance(rec.get("cwd"), str) and rec["cwd"] and not cwd:
                cwd = rec["cwd"]
            if isinstance(rec.get("gitBranch"), str) and rec["gitBranch"]:
                branch = rec["gitBranch"]

            ts = rec.get("timestamp") if isinstance(rec.get("timestamp"), str) else None
            if ts:
                if started_at is None:
                    started_at = ts
                ended_at = ts

            if rec.get("isMeta") is True:
                continue

            rtype = rec.get("type")
            msg = rec.get("message")
            if rtype in ("user", "assistant") and isinstance(msg, dict):
                text, touched = _extract_claude_text(msg.get("content"))
                for f in touched:
                    rel = f[len(cwd) + 1 :] if (cwd and f.startswith(cwd + "/")) else f
                    if rel not in seen_files:
                        seen_files.add(rel)
                        files.append(rel)
                if text and not (rtype == "user" and _is_claude_meta_text(text)):
                    model = msg.get("model") if isinstance(msg.get("model"), str) else None
                    turns.append(
                        TranscriptTurn(
                            role="user" if rtype == "user" else "agent",
                            text=text,
                            timestamp=ts,
                            model=model if rtype == "assistant" else None,
                        )
                    )

        if not turns:
            return None

        effective_cwd = infer_effective_cwd(cwd, files)
        return ScannedSession(
            agent="claude-code",
            source_session_id=session_id,
            title=derive_title(turns, f"claude-{session_id[:8]}"),
            turns=turns,
            cwd=effective_cwd,
            branch=branch,
            files=files[:40],
            parent_refs=parent_refs,
            started_at=started_at,
            ended_at=ended_at,
            status="done",
        )
