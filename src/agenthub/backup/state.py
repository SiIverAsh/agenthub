"""Persistent JSON state store for AgentHub backup runs."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, Field

MAX_HISTORY_RECORDS: Final[int] = 30


class BackupRunRecord(BaseModel):
    """Single backup execution record stored in backup state history."""

    status: Literal["success", "failed"]
    started_at: str
    finished_at: str
    duration_ms: int = 0
    snapshot_bytes: int = 0
    uploaded_bytes: int = 0
    encrypted: bool = True
    file_id: str | None = None
    file_name: str | None = None
    remote_folder: str | None = None
    md5_checksum: str | None = None
    verified: bool = False
    error_code: str | None = None
    error: str | None = None


class BackupState(BaseModel):
    """Latest backup watermark, metadata, and failed-run cleanup queue."""

    last_status: Literal["idle", "success", "failed"] = "idle"
    last_started_at: str | None = None
    last_finished_at: str | None = None
    last_success_at: str | None = None
    last_file_id: str | None = None
    last_file_name: str | None = None
    last_remote_folder: str | None = None
    last_snapshot_bytes: int = 0
    last_uploaded_bytes: int = 0
    last_md5: str | None = None
    last_verified: bool = False
    last_error_code: str | None = None
    last_error: str | None = None
    pending_cleanup_dirs: list[str] = Field(default_factory=list)
    history: list[BackupRunRecord] = Field(default_factory=list)

    def record_success(
        self,
        record: BackupRunRecord,
        *,
        remaining_cleanup_dirs: list[str] | None = None,
    ) -> BackupState:
        """Return updated state after a successful backup run."""
        updated_history = [record, *self.history][:MAX_HISTORY_RECORDS]
        return self.model_copy(
            update={
                "last_status": "success",
                "last_started_at": record.started_at,
                "last_finished_at": record.finished_at,
                "last_success_at": record.finished_at,
                "last_file_id": record.file_id,
                "last_file_name": record.file_name,
                "last_remote_folder": record.remote_folder,
                "last_snapshot_bytes": record.snapshot_bytes,
                "last_uploaded_bytes": record.uploaded_bytes,
                "last_md5": record.md5_checksum,
                "last_verified": record.verified,
                "last_error_code": None,
                "last_error": None,
                "pending_cleanup_dirs": list(remaining_cleanup_dirs or []),
                "history": updated_history,
            }
        )

    def record_failure(
        self,
        record: BackupRunRecord,
        *,
        preserved_tmp_dir: Path | None = None,
    ) -> BackupState:
        """Return updated state after a failed run without altering watermark."""
        updated_history = [record, *self.history][:MAX_HISTORY_RECORDS]
        cleanup_dirs = list(self.pending_cleanup_dirs)
        if preserved_tmp_dir is not None:
            dir_str = str(preserved_tmp_dir)
            if dir_str not in cleanup_dirs:
                cleanup_dirs.append(dir_str)
        return self.model_copy(
            update={
                "last_status": "failed",
                "last_started_at": record.started_at,
                "last_finished_at": record.finished_at,
                "last_verified": False,
                "last_error_code": record.error_code,
                "last_error": record.error,
                "pending_cleanup_dirs": cleanup_dirs,
                "history": updated_history,
            }
        )


def load_backup_state(state_path: Path) -> BackupState:
    """Load backup state from JSON, returning idle defaults if absent.

    Args:
        state_path: Path to ``backup_state.json``.

    Returns:
        Validated ``BackupState`` instance.
    """
    try:
        raw = state_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return BackupState()
    data = json.loads(raw)
    return BackupState.model_validate(data)


def save_backup_state(state_path: Path, state: BackupState) -> Path:
    """Persist backup state atomically with ``0600`` permissions.

    Args:
        state_path: Destination JSON file path.
        state: State snapshot to write.

    Returns:
        Resolved path to the saved state file.
    """
    target = state_path.expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = state.model_dump_json(indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=".backup-state.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target
