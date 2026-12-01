"""Single-session incremental sync with client-side redaction and offline outbox fallback."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agenthub.adapters import (
    ADAPTER_REGISTRY,
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CodexAdapter,
    CopilotAdapter,
)
from agenthub.adapters.base import ScannedSession, scanned_to_push_item
from agenthub.config import ClientConfig, is_path_excluded
from agenthub.models import SessionPushBatchRequest
from agenthub.outbox import (
    count_outbox,
    enqueue_session,
    flush_outbox,
    get_debounce_dir,
    get_outbox_dir,
    is_non_retryable_error,
    mark_pushed,
    should_debounce,
)
from agenthub.redactor import redact_session_item


@dataclass
class SyncOneResult:
    status: str  # pushed | queued | skipped_excluded | skipped_debounced | not_found
    node_id: str | None = None
    short_label: str | None = None
    project_id: str | None = None
    created: bool = False
    updated: bool = False
    skipped: bool = False
    redaction_count: int = 0
    outbox_flushed: int = 0
    outbox_remaining: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "node_id": self.node_id,
            "short_label": self.short_label,
            "project_id": self.project_id,
            "created": self.created,
            "updated": self.updated,
            "skipped": self.skipped,
            "redaction_count": self.redaction_count,
            "outbox_flushed": self.outbox_flushed,
            "outbox_remaining": self.outbox_remaining,
            "error": self.error,
        }


def _scan_single_session(
    agent: str,
    session_id: str,
    transcript_path: str | Path | None = None,
    cwd_hint: str | None = None,
    project_filter: Path | None = None,
) -> ScannedSession | None:
    if agent == "antigravity":
        adapter = AntigravityAdapter(use_live_service=False)
        return adapter.scan_single(
            conv_id=session_id,
            transcript_path=transcript_path,
            cwd_hint=cwd_hint,
        )
    if agent == "claude-code":
        return ClaudeCodeAdapter().scan_single(
            session_id=session_id,
            transcript_path=transcript_path,
            cwd_hint=cwd_hint,
        )
    if agent == "codex":
        return CodexAdapter().scan_single(
            session_id=session_id,
            transcript_path=transcript_path,
            cwd_hint=cwd_hint,
        )
    if agent in ("copilot", "github-copilot"):
        return CopilotAdapter().scan_single(
            session_id=session_id,
            transcript_path=transcript_path,
            cwd_hint=cwd_hint,
        )

    cls = ADAPTER_REGISTRY.get(agent)
    if not cls:
        return None
    adapter = cls()
    scanned = adapter.scan(project_filter=project_filter, limit=100)
    for sess in scanned:
        if sess.source_session_id == session_id:
            if cwd_hint and not sess.cwd:
                sess.cwd = cwd_hint
            return sess
    return None


def sync_single_session(
    cfg: ClientConfig,
    push_fn: Callable[[SessionPushBatchRequest], dict[str, Any]],
    *,
    session_id: str,
    agent: str = "antigravity",
    transcript_path: str | Path | None = None,
    cwd: str | None = None,
    project_override: Path | str | None = None,
    host_id: str | None = None,
    include_dirty: bool = False,
    infer_git_edges: bool = True,
    queue_on_error: bool = True,
    flush_queued: bool = True,
    debounce_seconds: float = 0.0,
) -> SyncOneResult:
    """Parse, redact client-side, and push one session, queueing into outbox on error if enabled."""
    eff_host = host_id or cfg.host_id
    target_path = str(project_override) if project_override else cwd
    if is_path_excluded(target_path, cfg.exclude_paths):
        return SyncOneResult(status="skipped_excluded")

    debounce_dir = get_debounce_dir(cfg.data_dir)
    debounce_key = f"{eff_host}:{agent}:{session_id}"
    if debounce_seconds > 0 and should_debounce(debounce_dir, debounce_key, debounce_seconds):
        return SyncOneResult(status="skipped_debounced")

    proj_filter = Path(project_override).expanduser() if project_override else (
        Path(cwd).expanduser() if cwd else None
    )
    sess = _scan_single_session(
        agent=agent,
        session_id=session_id,
        transcript_path=transcript_path,
        cwd_hint=cwd,
        project_filter=proj_filter,
    )
    if not sess:
        return SyncOneResult(status="not_found")

    item = scanned_to_push_item(
        sess,
        host_id=eff_host,
        project_override=project_override,
        include_dirty_patch=include_dirty,
    )
    if is_path_excluded(item.local_path, cfg.exclude_paths):
        return SyncOneResult(status="skipped_excluded")

    # Always redact client-side BEFORE writing to disk (outbox) or sending over the network
    cleaned, counts = redact_session_item(item)
    redaction_total = sum(counts.values())
    outbox_dir = get_outbox_dir(cfg.data_dir)

    try:
        resp = push_fn(SessionPushBatchRequest(sessions=[cleaned], infer_git_edges=infer_git_edges))
    except Exception as exc:
        if is_non_retryable_error(exc):
            if queue_on_error:
                return SyncOneResult(
                    status="rejected",
                    project_id=cleaned.project_id,
                    redaction_count=redaction_total,
                    outbox_remaining=count_outbox(outbox_dir),
                    error=str(exc),
                )
            raise
        if queue_on_error:
            enqueue_session(outbox_dir, cleaned)
            return SyncOneResult(
                status="queued",
                project_id=cleaned.project_id,
                redaction_count=redaction_total,
                outbox_remaining=count_outbox(outbox_dir),
                error=str(exc),
            )
        raise

    mark_pushed(debounce_dir, debounce_key)

    flushed = 0
    remaining = count_outbox(outbox_dir)
    if flush_queued and remaining > 0:
        flushed, remaining = flush_outbox(outbox_dir, push_fn, infer_git_edges=infer_git_edges)

    first = (resp.get("results") or [None])[0]
    return SyncOneResult(
        status="pushed",
        node_id=first.get("node_id") if isinstance(first, dict) else None,
        short_label=first.get("short_label") if isinstance(first, dict) else None,
        project_id=first.get("project_id") if isinstance(first, dict) else cleaned.project_id,
        created=bool(first.get("created")) if isinstance(first, dict) else bool(resp.get("created_count")),
        updated=bool(first.get("updated")) if isinstance(first, dict) else bool(resp.get("updated_count")),
        skipped=bool(first.get("skipped")) if isinstance(first, dict) else bool(resp.get("skipped_count")),
        redaction_count=redaction_total,
        outbox_flushed=flushed,
        outbox_remaining=remaining,
    )
