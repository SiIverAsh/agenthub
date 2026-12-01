"""Base classes and zero-token summary utilities for agent adapters."""

from __future__ import annotations

import os
import re
from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from agenthub.config import default_host_id, default_os_label
from agenthub.git_anchor import capture_dirty_patch, infer_commit_at_time, resolve_project_anchor
from agenthub.models import SessionPushItem, TranscriptTurn

MAX_TURN_CHARS = 8000
MAX_TURNS_PER_SESSION = 160

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_NOISE_HOME_DIRS = frozenset(
    {
        ".vscode",
        ".vscode-insiders",
        ".cursor",
        ".gemini",
        ".codex",
        ".claude",
        ".agents",
        ".config",
        ".cache",
        ".local",
        ".npm",
        ".cargo",
        ".rustup",
        ".pyenv",
        ".nvm",
        ".ssh",
        ".trash",
        "library",
        "appdata",
    }
)
_NOISE_PATH_SEGMENTS = frozenset({"dsh_home"})
_NOISE_SYS_PREFIXES = (
    "/tmp/",
    "/private/tmp/",
    "/var/",
    "/private/var/",
    "/etc/",
    "/usr/",
    "/opt/",
    "/system/",
    "/applications/",
    "/dev/",
    "/proc/",
)
_GENERIC_CONTAINER_NAMES = frozenset(
    {
        "",
        "dsh_home",
        "default-workspace",
        "documents",
        "desktop",
        "downloads",
        "code",
        "work",
        "workspace",
        "projects",
        "repos",
    }
)


def _is_abs_path_str(raw: str) -> bool:
    return raw.startswith("/") or raw.startswith("\\\\") or bool(_WIN_DRIVE_RE.match(raw))


def _is_noise_file_path(raw: str, home_str: str) -> bool:
    norm = raw.replace("\\", "/")
    low = norm.lower()
    parts = [p.lower() for p in norm.split("/") if p]
    if any(seg in _NOISE_PATH_SEGMENTS for seg in parts):
        return True
    home_norm = home_str.replace("\\", "/").rstrip("/").lower()
    if home_norm and low.startswith(home_norm + "/"):
        rel_first = low[len(home_norm) + 1 :].split("/", 1)[0]
        return rel_first in _NOISE_HOME_DIRS
    if any(low.startswith(pref) for pref in _NOISE_SYS_PREFIXES):
        return True
    return False


def _is_generic_cwd(cwd_path: Path, home_path: Path) -> bool:
    if cwd_path == cwd_path.parent or cwd_path == home_path:
        return True
    if cwd_path.name.lower() in _GENERIC_CONTAINER_NAMES:
        return True
    return False


def _find_git_or_anchor_root(file_path: Path, home_path: Path) -> Path | None:
    cur = file_path.parent
    for _ in range(8):
        if cur == cur.parent or cur == home_path:
            break
        try:
            if cur.exists() and ((cur / ".git").exists() or (cur / ".agenthub-project").exists()):
                return cur
        except OSError:
            break
        cur = cur.parent
    return None


def _logical_parent_dir(file_path: Path) -> Path:
    parent = file_path.parent
    # Project-local config subdirs (e.g. <proj>/.vscode/settings.json) belong to <proj>
    if parent.name.lower() in (".vscode", ".github", ".idea") and parent.parent != parent:
        return parent.parent
    return parent


def infer_effective_cwd(
    cwd: str | None,
    files: list[str],
    *,
    home_dir: Path | None = None,
) -> str | None:
    """Refine a session's working directory using actually touched files.

    When a user launches a CLI agent (e.g. dsh/codex/claude) from an unrelated terminal
    directory (or from $HOME / dsh_home) and exclusively edits files inside another
    project directory, this corrects the session cwd to the actual project directory
    while leaving normal sessions that touch files inside `cwd` untouched.
    """
    if not files:
        return cwd

    home_path = (home_dir or Path.home()).expanduser()
    try:
        home_resolved = home_path.resolve()
    except OSError:
        home_resolved = home_path
    home_str = str(home_resolved)

    cwd_path: Path | None = None
    cwd_norm = ""
    cwd_is_generic = True
    if cwd and cwd.strip():
        cwd_path = Path(cwd.strip()).expanduser()
        try:
            if cwd_path.exists():
                cwd_path = cwd_path.resolve()
        except OSError:
            pass
        cwd_norm = str(cwd_path).replace("\\", "/").rstrip("/")
        cwd_is_generic = _is_generic_cwd(cwd_path, home_resolved)

    cwd_hits = 0
    external_files: list[Path] = []
    for raw in files:
        cleaned = (raw or "").strip()
        if not cleaned or _is_noise_file_path(cleaned, home_str):
            continue
        if not _is_abs_path_str(cleaned):
            # Relative path implies the adapter stripped `cwd/` prefix or tool ran in `cwd`
            cwd_hits += 1
            continue
        norm = cleaned.replace("\\", "/")
        if cwd_norm and (norm == cwd_norm or norm.startswith(cwd_norm + "/")):
            cwd_hits += 1
            continue
        external_files.append(Path(cleaned))

    # If the session actually touched files in a concrete cwd, trust cwd
    if cwd_path is not None and not cwd_is_generic and cwd_hits > 0:
        return cwd

    if not external_files:
        return cwd

    # 1. Prefer explicit Git repo or .agenthub-project roots discovered from external files
    anchor_counts: Counter[Path] = Counter()
    for fp in external_files:
        root = _find_git_or_anchor_root(fp, home_resolved)
        if root is not None:
            anchor_counts[root] += 1

    if anchor_counts:
        best_root, best_count = anchor_counts.most_common(1)[0]
        if best_count / len(external_files) >= 0.6:
            return str(best_root)

    # 2. Group non-Git external files by logical parent directory, folding child dirs into ancestor dirs
    parents = [_logical_parent_dir(fp) for fp in external_files]
    valid_parents = [p for p in parents if not _is_generic_cwd(p, home_resolved)]
    if not valid_parents:
        return cwd

    # Fold subdirectories into any shallower directory present in valid_parents
    unique_parents = sorted(set(valid_parents), key=lambda p: len(p.parts))
    dir_counts: Counter[Path] = Counter()
    for p in valid_parents:
        chosen = p
        for cand in unique_parents:
            if cand != p and cand in p.parents:
                chosen = cand
                break
        dir_counts[chosen] += 1

    best_dir, best_count = dir_counts.most_common(1)[0]

    # If files are spread across sibling subdirs (e.g. proj/src/a.py and proj/tests/b.py),
    # check whether their common ancestor is a concrete project directory.
    if best_count / len(valid_parents) < 0.6 and len(valid_parents) >= 2:
        try:
            common = Path(os.path.commonpath([str(p) for p in valid_parents]))
            if not _is_generic_cwd(common, home_resolved) and common != home_resolved.parent:
                best_dir = common
                best_count = len(valid_parents)
        except ValueError:
            pass

    min_required = 1 if (cwd_path is None or cwd_is_generic) else 2
    if best_count >= min_required and (best_count / len(valid_parents)) >= 0.6:
        return str(best_dir)
    return cwd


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
    inferred_cwd = infer_effective_cwd(session.cwd, session.files) if not project_override else None
    target_path = project_override or inferred_cwd or session.cwd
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
