"""Snapshot filename parsing, date selection, and retention cleanup."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Final, Literal

from agenthub.backup.drive_client import DriveBackend, DriveFile

_SNAPSHOT_FILENAME_RE: Final[re.Pattern[str]] = re.compile(
    r"^agenthub-(\d{8})-(\d{6})\.(tar|db)\.zst(\.enc|\.age)?$"
)


@dataclass(frozen=True)
class ParsedSnapshotName:
    """Structured components extracted from a backup snapshot filename."""

    filename: str
    backup_date: date
    timestamp: datetime
    archive_kind: Literal["tar", "db"]
    encrypted: bool


@dataclass(frozen=True)
class RetentionResult:
    """Summary of expired snapshots deleted and any non-fatal delete errors."""

    deleted: tuple[DriveFile, ...]
    failed: tuple[tuple[DriveFile, str], ...]


def build_snapshot_filename(
    timestamp: datetime,
    *,
    archive_kind: Literal["tar", "db"] = "tar",
    encrypted: bool = True,
) -> str:
    """Build canonical snapshot filename ``agenthub-YYYYMMDD-HHMMSS...``.

    Args:
        timestamp: Snapshot timestamp (local or UTC).
        archive_kind: ``"tar"`` (DB + blobs) or ``"db"`` (SQLite only).
        encrypted: Whether the file is encrypted (appends ``.enc``).

    Returns:
        Canonical backup filename string.
    """
    stamp = timestamp.strftime("%Y%m%d-%H%M%S")
    suffix = ".enc" if encrypted else ""
    return f"agenthub-{stamp}.{archive_kind}.zst{suffix}"


def date_prefix_for(timestamp: datetime) -> str:
    """Return same-day filename prefix ``agenthub-YYYYMMDD-``."""
    return f"agenthub-{timestamp.strftime('%Y%m%d')}-"


def month_folder_for(timestamp: datetime) -> str:
    """Return Google Drive month subfolder name ``YYYY-MM``."""
    return timestamp.strftime("%Y-%m")


def parse_snapshot_filename(filename: str) -> ParsedSnapshotName | None:
    """Parse a canonical AgentHub backup filename.

    Unrecognized filenames return ``None`` so retention never touches
    unrelated files inside the shared Drive folder.

    Args:
        filename: File basename (no directory prefix).

    Returns:
        ``ParsedSnapshotName`` if matched and valid, otherwise ``None``.
    """
    match = _SNAPSHOT_FILENAME_RE.match(filename.strip())
    if not match:
        return None
    date_part, time_part, kind_raw, enc_suffix = match.groups()
    try:
        parsed_dt = datetime.strptime(f"{date_part}{time_part}", "%Y%m%d%H%M%S")
    except ValueError:
        return None
    archive_kind: Literal["tar", "db"] = "tar" if kind_raw == "tar" else "db"
    return ParsedSnapshotName(
        filename=filename.strip(),
        backup_date=parsed_dt.date(),
        timestamp=parsed_dt,
        archive_kind=archive_kind,
        encrypted=enc_suffix is not None,
    )


def select_latest_for_date(
    files: Sequence[DriveFile],
    target_date: date,
) -> tuple[DriveFile, ParsedSnapshotName] | None:
    """Return the newest snapshot matching ``target_date``, or ``None``."""
    matches: list[tuple[DriveFile, ParsedSnapshotName]] = []
    for drive_file in files:
        parsed = parse_snapshot_filename(drive_file.name)
        if parsed is not None and parsed.backup_date == target_date:
            matches.append((drive_file, parsed))
    if not matches:
        return None
    matches.sort(
        key=lambda pair: (pair[1].timestamp, pair[0].modified_time, pair[0].file_id),
        reverse=True,
    )
    return matches[0]


def select_expired_backups(
    files: Sequence[DriveFile],
    *,
    retention_days: int,
    today: date | None = None,
) -> list[tuple[DriveFile, ParsedSnapshotName]]:
    """Select snapshot files strictly older than ``retention_days``.

    Args:
        files: Drive files returned from listing the backup folder tree.
        retention_days: Number of days to retain snapshots.
        today: Reference date (defaults to current local date).

    Returns:
        Expired ``(DriveFile, ParsedSnapshotName)`` pairs sorted oldest first.
    """
    if retention_days < 1:
        raise ValueError(f"retention_days must be >= 1, got {retention_days}.")
    reference_today = today or datetime.now().date()
    cutoff_date = reference_today - timedelta(days=retention_days)

    expired: list[tuple[DriveFile, ParsedSnapshotName]] = []
    for drive_file in files:
        parsed = parse_snapshot_filename(drive_file.name)
        if parsed is None:
            continue
        if parsed.backup_date < cutoff_date:
            expired.append((drive_file, parsed))

    expired.sort(key=lambda pair: (pair[1].timestamp, pair[0].name))
    return expired


def apply_retention_policy(
    drive_client: DriveBackend,
    *,
    retention_days: int,
    today: date | None = None,
    logger: logging.Logger | None = None,
) -> RetentionResult:
    """Delete expired snapshots from Drive without failing the parent backup.

    Logs each file ID and name before deletion. Any deletion error is
    logged at ``WARNING`` level and returned in ``RetentionResult.failed``.

    Args:
        drive_client: Drive client implementing ``DriveBackend``.
        retention_days: Maximum snapshot age in days to retain.
        today: Optional reference date (for deterministic tests).
        logger: Optional logger receiving structured JSON lines.

    Returns:
        ``RetentionResult`` listing deleted files and any delete failures.
    """
    log = logger or logging.getLogger(__name__)
    files = drive_client.list_snapshots()
    expired = select_expired_backups(
        files,
        retention_days=retention_days,
        today=today,
    )
    deleted: list[DriveFile] = []
    failed: list[tuple[DriveFile, str]] = []

    for drive_file, parsed in expired:
        log.info(
            "%s",
            json.dumps(
                {
                    "ts": _utc_now_iso(),
                    "level": "INFO",
                    "event": "backup_retention_delete",
                    "file_id": drive_file.file_id,
                    "file_name": drive_file.name,
                    "backup_date": parsed.backup_date.isoformat(),
                    "retention_days": retention_days,
                },
                ensure_ascii=False,
            ),
        )
        try:
            drive_client.delete_file(drive_file.file_id)
        except Exception as exc:
            err_msg = str(exc)
            failed.append((drive_file, err_msg))
            log.warning(
                "%s",
                json.dumps(
                    {
                        "ts": _utc_now_iso(),
                        "level": "WARNING",
                        "event": "backup_retention_delete_failed",
                        "file_id": drive_file.file_id,
                        "file_name": drive_file.name,
                        "error": err_msg,
                    },
                    ensure_ascii=False,
                ),
            )
            continue
        deleted.append(drive_file)

    return RetentionResult(deleted=tuple(deleted), failed=tuple(failed))


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
