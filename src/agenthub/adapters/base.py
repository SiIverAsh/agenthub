"""Base classes and zero-token summary utilities for agent adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from agenthub.config import default_host_id, default_os_label
from agenthub.git_anchor import capture_dirty_patch, infer_commit_at_time, resolve_project_anchor
from agenthub.models import SessionPushItem, TranscriptTurn

MAX_TURN_CHARS = 8000
MAX_TURNS_PER_SESSION = 160


@dataclass
class ScannedSession:
    agent: str
    source_session_id: str
    title: str
    turns: list[TranscriptTurn] = field(default_factory=list)
    cwd: str | None = None
    remote_hint: str | None = None
    branch: str | None = None
    start_commit: str | None = None
    end_commit: str | None = None
    files: list[str] = field(default_factory=list)
    parent_refs: list[str] = field(default_factory=list)
    started_at: str | None = None
    ended_at: str | None = None
    status: str = "done"


def truncate_turn_text(text: str, max_chars: int = MAX_TURN_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rstrip() + f"\n... [truncated {len(cleaned) - max_chars} chars]"


def derive_title(turns: list[TranscriptTurn], fallback: str) -> str:
    for t in turns:
        if t.role == "user" and t.text.strip():
            first_line = t.text.strip().splitlines()[0].strip()
            first_line = first_line.lstrip("#>-* ").strip()
            if first_line:
                return first_line[:72] + ("..." if len(first_line) > 72 else "")
    return fallback


def build_zero_token_summary(turns: list[TranscriptTurn], files: list[str]) -> str:
    """Construct a compact, zero-LLM-cost summary for fast historical backfill."""
    first_user = next((t.text.strip() for t in turns if t.role == "user" and t.text.strip()), "")
    last_agent = next(
        (t.text.strip() for t in reversed(turns) if t.role != "user" and t.text.strip()), ""
    )
    parts: list[str] = []
    if first_user:
        parts.append("Goal: " + " ".join(first_user.splitlines())[:220])
    if last_agent:
        parts.append("Latest outcome: " + " ".join(last_agent.splitlines())[:320])
    if files:
        preview = ", ".join(files[:8])
        suffix = f" (+{len(files) - 8} more)" if len(files) > 8 else ""
        parts.append(f"Touched files: {preview}{suffix}")
    return "\n".join(parts)


def scanned_to_push_item(
    session: ScannedSession,
    host_id: str,
    project_override: Path | str | None = None,
    include_dirty_patch: bool = False,
) -> SessionPushItem:
    """Convert a ScannedSession into a normalized SessionPushItem anchored to a project."""
    target_path = project_override or session.cwd
    anchor = resolve_project_anchor(
        target_path,
        fallback_name=f"{session.agent}-unassigned",
        remote_hint=session.remote_hint,
    )

    # Trim oversized turn lists while preserving opening goal and recent tail
    turns = session.turns
    if len(turns) > MAX_TURNS_PER_SESSION:
        head_n = 20
        tail_n = MAX_TURNS_PER_SESSION - head_n
        turns = (
            turns[:head_n]
            + [
                TranscriptTurn(
                    role="system",
                    text=f"[AgentHub omitted {len(turns) - MAX_TURNS_PER_SESSION} intermediate turns]",
                )
            ]
            + turns[-tail_n:]
        )
    compact_turns = [
        t.model_copy(update={"text": truncate_turn_text(t.text)}) for t in turns if t.text.strip()
    ]

    effective_branch = session.branch or anchor.branch or "main"
    end_commit = (
        session.end_commit
        or infer_commit_at_time(anchor.local_path, session.ended_at, branch=effective_branch)
        or anchor.head_commit
    )
    start_commit = (
        session.start_commit
        or infer_commit_at_time(anchor.local_path, session.started_at, branch=effective_branch)
        or end_commit
    )
    dirty_patch = capture_dirty_patch(anchor.local_path) if (include_dirty_patch and anchor.local_path) else None

    summary = build_zero_token_summary(compact_turns, session.files)
    title = session.title.strip() if session.title else derive_title(compact_turns, session.source_session_id[:12])

    return SessionPushItem(
        project_id=anchor.project_id,
        project_name=anchor.name,
        remote_url=anchor.remote_url,
        root_commit=anchor.root_commit,
        host_id=host_id,
        hostname=default_host_id(),
        os=default_os_label(),
        local_path=anchor.local_path,
        agent=session.agent,
        source_session_id=session.source_session_id,
        branch=effective_branch,
        start_commit=start_commit,
        end_commit=end_commit,
        status=session.status if session.status in ("done", "running", "paused", "merged", "archived") else "done",  # type: ignore[arg-type]
        title=title,
        handoff_summary=summary,
        files=session.files[:40],
        parent_ids=session.parent_refs,
        started_at=session.started_at,
        ended_at=session.ended_at,
        dirty_patch=dirty_patch,
        transcript=compact_turns,
    )


class BaseAdapter(ABC):
    name: str = "base"

    @abstractmethod
    def scan(
        self,
        project_filter: Path | None = None,
        limit: int | None = None,
    ) -> list[ScannedSession]:
        """Read-only scan of local agent session logs."""
