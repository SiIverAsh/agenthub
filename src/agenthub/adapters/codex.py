"""Read-only adapter for local OpenAI Codex CLI session JSONL files."""

from __future__ import annotations

import json
import re
from pathlib import Path

from agenthub.adapters.base import (
    BaseAdapter,
    ScannedSession,
    derive_title,
    infer_effective_cwd,
)
from agenthub.models import TranscriptTurn

_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.MULTILINE)
_BOILERPLATE_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<INSTRUCTIONS>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<app-context>",
    "<skills_instructions>",
    "<user_instructions>",
    "<codex_internal_context",
    "<subagent_notification>",
)


_INTERNAL_CTX_TAG_RE = re.compile(r"<codex_internal_context[^>]*>([\s\S]*?)</codex_internal_context>")


def _clean_codex_user_text(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("<codex_internal_context"):
        # Remove leading internal context blocks and keep any real user prompt after them
        remainder = _INTERNAL_CTX_TAG_RE.sub("", stripped).strip()
        if remainder:
            return remainder
        return ""
    if any(stripped.startswith(prefix) for prefix in _BOILERPLATE_PREFIXES):
        return ""
    return stripped


def _extract_message_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                itype = item.get("type")
                if itype in ("reasoning", "tool_call", "function_call"):
                    continue
                t = item.get("text") or item.get("output_text") or item.get("input_text")
                if isinstance(t, str) and t.strip():
                    parts.append(t.strip())
        return "\n".join(parts).strip()
    return ""


def _extract_files_from_args(raw_args: str, cwd: str | None) -> list[str]:
    found: list[str] = []
    for match in _PATCH_FILE_RE.findall(raw_args):
        f = match.strip()
        if f:
            found.append(f)
    if raw_args.lstrip().startswith("{"):
        try:
            obj = json.loads(raw_args)
            if isinstance(obj, dict):
                for k in ("path", "file_path", "target_file"):
                    v = obj.get(k)
                    if isinstance(v, str) and v.strip():
                        rel = v.strip()
                        if cwd and rel.startswith(cwd + "/"):
                            rel = rel[len(cwd) + 1 :]
                        found.append(rel)
        except json.JSONDecodeError:
            pass
    return found


class CodexAdapter(BaseAdapter):
    name = "codex"

    def __init__(self, sessions_dir: Path | None = None) -> None:
        self.sessions_dir = (sessions_dir or Path.home() / ".codex" / "sessions").expanduser()

    def scan(
        self,
        project_filter: Path | None = None,
        limit: int | None = None,
    ) -> list[ScannedSession]:
        if not self.sessions_dir.exists():
            return []

        filter_resolved = project_filter.expanduser().resolve() if project_filter else None
        jsonl_files = sorted(
            self.sessions_dir.rglob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )

        sessions: list[ScannedSession] = []
        for jf in jsonl_files:
            parsed = self._parse_rollout(jf)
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
        """Fast single-session parser for Codex hook-driven incremental push."""
        target: Path | None = Path(transcript_path).expanduser() if transcript_path else None
        if target is None or not target.exists():
            target = None
            if self.sessions_dir.exists():
                matches = sorted(
                    self.sessions_dir.rglob(f"*{session_id}*.jsonl"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if matches:
                    target = matches[0]
        if target is None or not target.exists():
            return None
        parsed = self._parse_rollout(target)
        if not parsed or not parsed.turns:
            return None
        if cwd_hint and not parsed.cwd:
            parsed.cwd = cwd_hint.strip()
        return parsed

    def _parse_rollout(self, jsonl_path: Path) -> ScannedSession | None:
        session_id = jsonl_path.stem
        cwd: str | None = None
        branch: str | None = None
        start_commit: str | None = None
        end_commit: str | None = None
        remote_url: str | None = None
        model: str | None = None
        started_at: str | None = None
        ended_at: str | None = None
        turns: list[TranscriptTurn] = []
        files: list[str] = []
        seen_files: set[str] = set()
        parent_refs: list[str] = []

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

            ts = rec.get("timestamp") if isinstance(rec.get("timestamp"), str) else None
            if ts:
                if started_at is None:
                    started_at = ts
                ended_at = ts

            rtype = rec.get("type")
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}

            if rtype == "session_meta":
                sid = payload.get("id") or payload.get("session_id")
                if isinstance(sid, str) and sid:
                    session_id = sid
                if isinstance(payload.get("cwd"), str) and payload["cwd"]:
                    cwd = payload["cwd"]
                elif isinstance(payload.get("runtime_workspace_roots"), list) and payload["runtime_workspace_roots"]:
                    first_root = payload["runtime_workspace_roots"][0]
                    if isinstance(first_root, str) and first_root:
                        cwd = first_root
                if isinstance(payload.get("timestamp"), str) and not started_at:
                    started_at = payload["timestamp"]

                for pkey in ("forked_from_id", "parent_thread_id"):
                    pval = payload.get(pkey)
                    if isinstance(pval, str) and pval and pval != session_id and pval not in parent_refs:
                        parent_refs.append(pval)

                git_info = payload.get("git")
                if isinstance(git_info, dict):
                    branch = git_info.get("branch") or branch
                    raw_sha = git_info.get("commit_hash")
                    if isinstance(raw_sha, str) and raw_sha.strip():
                        short_sha = raw_sha.strip()[:10]
                        if start_commit is None:
                            start_commit = short_sha
                        end_commit = short_sha
                    remote_url = git_info.get("repository_url") or remote_url

            elif rtype == "turn_context":
                if isinstance(payload.get("cwd"), str) and payload["cwd"] and not cwd:
                    cwd = payload["cwd"]
                if isinstance(payload.get("model"), str):
                    model = payload["model"]
                git_info = payload.get("git")
                if isinstance(git_info, dict):
                    branch = git_info.get("branch") or branch
                    raw_sha = git_info.get("commit_hash")
                    if isinstance(raw_sha, str) and raw_sha.strip():
                        short_sha = raw_sha.strip()[:10]
                        if start_commit is None:
                            start_commit = short_sha
                        end_commit = short_sha

            elif rtype == "response_item":
                ptype = payload.get("type")
                if ptype == "message":
                    role_raw = str(payload.get("role", "")).lower()
                    text = _extract_message_text(payload.get("content"))
                    if role_raw == "user" and text:
                        clean_u = _clean_codex_user_text(text)
                        if not clean_u:
                            continue
                        if not turns or turns[-1].role != "user" or turns[-1].text != clean_u:
                            turns.append(TranscriptTurn(role="user", text=clean_u, timestamp=ts))
                    elif role_raw == "assistant" and text and (
                        not turns or turns[-1].role != "agent" or turns[-1].text != text
                    ):
                        turns.append(
                            TranscriptTurn(role="agent", text=text, timestamp=ts, model=model)
                        )
                elif ptype in ("function_call", "custom_tool_call"):
                    raw_args = str(payload.get("arguments") or payload.get("input") or "")
                    for f in _extract_files_from_args(raw_args, cwd):
                        if f not in seen_files:
                            seen_files.add(f)
                            files.append(f)

            elif rtype == "event_msg":
                etype = payload.get("type")
                msg = payload.get("message") or payload.get("last_agent_message")
                if etype == "user_message" and isinstance(msg, str) and msg.strip():
                    clean_msg = _clean_codex_user_text(msg)
                    if clean_msg and (
                        not turns or turns[-1].role != "user" or turns[-1].text != clean_msg
                    ):
                        turns.append(TranscriptTurn(role="user", text=clean_msg, timestamp=ts))
                elif etype in ("agent_message", "task_complete") and isinstance(msg, str) and msg.strip():
                    clean_msg = msg.strip()
                    if not turns or turns[-1].role != "agent" or turns[-1].text != clean_msg:
                        turns.append(
                            TranscriptTurn(role="agent", text=clean_msg, timestamp=ts, model=model)
                        )

            elif isinstance(rec.get("role"), str) and rec.get("content"):
                role_raw = rec["role"].lower()
                text = _extract_message_text(rec["content"])
                if role_raw == "user" and text:
                    clean_u = _clean_codex_user_text(text)
                    if clean_u:
                        turns.append(TranscriptTurn(role="user", text=clean_u, timestamp=ts))
                elif role_raw == "assistant" and text:
                    turns.append(TranscriptTurn(role="agent", text=text, timestamp=ts, model=model))

        if not turns:
            return None

        effective_cwd = infer_effective_cwd(cwd, files)
        effective_remote = remote_url if effective_cwd == cwd else None
        return ScannedSession(
            agent="codex",
            source_session_id=session_id,
            title=derive_title(turns, f"codex-{session_id[:8]}"),
            turns=turns,
            cwd=effective_cwd,
            remote_hint=effective_remote,
            branch=branch,
            start_commit=start_commit,
            end_commit=end_commit,
            files=files[:40],
            parent_refs=parent_refs,
            started_at=started_at,
            ended_at=ended_at,
            status="done",
        )
