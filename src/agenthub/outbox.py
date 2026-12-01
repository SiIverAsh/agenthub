"""Offline fail-open outbox queue and lightweight debounce stamps for hook-driven sync."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from agenthub.models import SessionPushBatchRequest, SessionPushItem

_NON_RETRYABLE_HTTP_RE = re.compile(
    r"\b(?:HTTP|AgentHub API)\s+(?:400|404|409|422)\b"
)


class NonRetryablePushError(RuntimeError):
    """Raised when the server permanently rejects a push payload (HTTP 400/404/409/422)."""


def is_non_retryable_error(exc: Exception) -> bool:
    """Return True if retrying the exact same payload cannot succeed."""
    if isinstance(exc, (NonRetryablePushError, ValueError)):
        return True
    return bool(_NON_RETRYABLE_HTTP_RE.search(str(exc)))


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _item_filename(item: SessionPushItem) -> str:
    raw = f"{item.host_id}:{item.agent}:{item.source_session_id}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{digest}.json"


def _atomic_write_text(path: Path, text: str) -> None:
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp.", suffix=".json", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def get_outbox_dir(data_dir: Path) -> Path:
    return data_dir.expanduser() / "outbox"


def get_debounce_dir(data_dir: Path) -> Path:
    return data_dir.expanduser() / "debounce"


def enqueue_session(outbox_dir: Path, item: SessionPushItem) -> Path:
    """Persist a client-redacted SessionPushItem to the offline outbox (deduped by session key)."""
    target = outbox_dir / _item_filename(item)
    _atomic_write_text(target, item.model_dump_json())
    return target


def list_outbox_files(outbox_dir: Path) -> list[Path]:
    if not outbox_dir.exists():
        return []
    files = [p for p in outbox_dir.glob("*.json") if p.is_file() and not p.name.startswith(".")]
    files.sort(key=lambda p: p.stat().st_mtime)
    return files


def count_outbox(outbox_dir: Path) -> int:
    return len(list_outbox_files(outbox_dir))


def get_deadletter_dir(outbox_dir: Path) -> Path:
    return outbox_dir / "deadletter"


def _quarantine_outbox_file(outbox_dir: Path, fpath: Path) -> Path:
    dead_dir = _ensure_private_dir(get_deadletter_dir(outbox_dir))
    dest = dead_dir / fpath.name
    try:
        os.replace(fpath, dest)
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
    except OSError:
        fpath.unlink(missing_ok=True)
    return dest


def flush_outbox(
    outbox_dir: Path,
    push_fn: Callable[[SessionPushBatchRequest], Any],
    batch_size: int = 10,
    infer_git_edges: bool = True,
) -> tuple[int, int]:
    """Push queued outbox items in chronological order, deleting each file only after success.

    Non-retryable poison-pill payloads (e.g. HTTP 400/409/422 or validation errors) are
    isolated per item and quarantined to `outbox/deadletter/` so they never block valid items.

    Returns (flushed_count, remaining_count).
    """
    files = list_outbox_files(outbox_dir)
    if not files:
        return 0, 0

    loaded: list[tuple[Path, SessionPushItem]] = []
    for fpath in files:
        try:
            item = SessionPushItem.model_validate_json(fpath.read_text(encoding="utf-8"))
            loaded.append((fpath, item))
        except Exception:
            # Drop corrupted queue files so they don't permanently jam flushing
            fpath.unlink(missing_ok=True)

    flushed = 0
    step = max(1, int(batch_size))
    for idx in range(0, len(loaded), step):
        chunk = loaded[idx : idx + step]
        sessions = [it for _, it in chunk]
        try:
            push_fn(SessionPushBatchRequest(sessions=sessions, infer_git_edges=infer_git_edges))
            for fpath, _ in chunk:
                fpath.unlink(missing_ok=True)
                flushed += 1
            continue
        except Exception as exc:
            if not is_non_retryable_error(exc):
                break
            if len(chunk) == 1:
                _quarantine_outbox_file(outbox_dir, chunk[0][0])
                continue

        # Isolate poison-pill item(s) within a rejected batch
        transient_failure = False
        for fpath, single_item in chunk:
            try:
                push_fn(
                    SessionPushBatchRequest(
                        sessions=[single_item], infer_git_edges=infer_git_edges
                    )
                )
                fpath.unlink(missing_ok=True)
                flushed += 1
            except Exception as item_exc:
                if is_non_retryable_error(item_exc):
                    _quarantine_outbox_file(outbox_dir, fpath)
                else:
                    transient_failure = True
                    break
        if transient_failure:
            break

    remaining = count_outbox(outbox_dir)
    return flushed, remaining


def _debounce_path(debounce_dir: Path, key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return debounce_dir / f"{digest}.stamp"


def should_debounce(debounce_dir: Path, key: str, min_interval_seconds: float) -> bool:
    """Return True if the same key was pushed within min_interval_seconds."""
    if min_interval_seconds <= 0:
        return False
    stamp = _debounce_path(debounce_dir, key)
    if not stamp.exists():
        return False
    try:
        elapsed = time.time() - stamp.stat().st_mtime
        return elapsed < min_interval_seconds
    except OSError:
        return False


def mark_pushed(debounce_dir: Path, key: str) -> None:
    """Update the debounce stamp for key."""
    stamp = _debounce_path(debounce_dir, key)
    try:
        _ensure_private_dir(debounce_dir)
        stamp.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass
