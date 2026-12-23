"""Consistent SQLite + blobs snapshot creation and safe archive extraction."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

SNAPSHOT_MANIFEST_NAME: Final[str] = "backup_manifest.json"
SQLITE_DB_FILENAME: Final[str] = "agenthub.db"
BLOBS_DIRNAME: Final[str] = "blobs"
ARCHIVE_FORMAT_VERSION: Final[int] = 1

_SQLITE_CONNECT_TIMEOUT_SECONDS: Final[float] = 30.0
_SQLITE_BUSY_TIMEOUT_MS: Final[int] = 15000
_BACKUP_PAGES_PER_STEP: Final[int] = 100
_BACKUP_STEP_SLEEP_SECONDS: Final[float] = 0.01


class SnapshotIntegrityError(RuntimeError):
    """Raised when a SQLite snapshot fails PRAGMA integrity_check."""


class SnapshotArchiveError(RuntimeError):
    """Raised when extracting or validating a snapshot archive fails."""


@dataclass(frozen=True)
class SnapshotMetadata:
    """Summary metadata describing a newly created consistent snapshot."""

    archive_path: Path
    archive_bytes: int
    db_bytes: int
    blob_count: int
    blobs_bytes: int
    user_version: int


@dataclass(frozen=True)
class RestoredSnapshot:
    """Details about a verified restored snapshot on disk."""

    output_path: Path
    db_path: Path
    blob_count: int
    is_full_archive: bool


def verify_sqlite_integrity(db_path: Path) -> int:
    """Run ``PRAGMA integrity_check`` on a SQLite database file.

    Args:
        db_path: Path to the SQLite database file to verify.

    Returns:
        The database ``PRAGMA user_version`` integer.

    Raises:
        FileNotFoundError: If ``db_path`` does not exist.
        SnapshotIntegrityError: If SQLite reports any integrity error.
    """
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(db_path, timeout=_SQLITE_CONNECT_TIMEOUT_SECONDS)
        rows = conn.execute("PRAGMA integrity_check;").fetchall()
        if rows != [("ok",)]:
            details = "; ".join(str(row[0]) for row in rows[:5])
            raise SnapshotIntegrityError(
                f"SQLite integrity_check failed for {db_path}: {details}"
            )
        version_row = conn.execute("PRAGMA user_version;").fetchone()
        return int(version_row[0]) if version_row else 0
    except SnapshotIntegrityError:
        raise
    except sqlite3.DatabaseError as exc:
        raise SnapshotIntegrityError(
            f"SQLite database error during integrity_check of {db_path}: {exc}"
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def create_sqlite_snapshot(source_db: Path, dest_db: Path) -> int:
    """Create a consistent SQLite copy using the online backup API.

    The source database remains readable and writable throughout the
    backup. Immediately verifies the resulting copy with
    ``PRAGMA integrity_check``.

    Args:
        source_db: Path to the live SQLite database.
        dest_db: Destination path for the snapshot file.

    Returns:
        Database ``PRAGMA user_version`` of the verified snapshot.

    Raises:
        FileNotFoundError: If ``source_db`` does not exist.
        SnapshotIntegrityError: If the snapshot fails integrity check.
    """
    if not source_db.is_file():
        raise FileNotFoundError(f"Source SQLite database not found: {source_db}")
    dest_db.parent.mkdir(parents=True, exist_ok=True)
    if dest_db.exists():
        dest_db.unlink()

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(
            source_db, timeout=_SQLITE_CONNECT_TIMEOUT_SECONDS
        )
        src_conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS};")
        dst_conn = sqlite3.connect(
            dest_db, timeout=_SQLITE_CONNECT_TIMEOUT_SECONDS
        )
        src_conn.backup(
            dst_conn,
            pages=_BACKUP_PAGES_PER_STEP,
            sleep=_BACKUP_STEP_SLEEP_SECONDS,
        )
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    return verify_sqlite_integrity(dest_db)


def create_snapshot_archive(
    data_dir: Path,
    archive_path: Path,
    *,
    db_path: Path | None = None,
    work_dir: Path | None = None,
) -> SnapshotMetadata:
    """Pack a verified SQLite snapshot and ``blobs/`` into a ``.tar`` file.

    Args:
        data_dir: AgentHub data directory containing ``agenthub.db`` and
            optional ``blobs/``.
        archive_path: Output ``.tar`` file path (uncompressed; compressed
            in the next pipeline stage with zstd).
        db_path: Optional explicit SQLite database path override.
        work_dir: Optional directory for intermediate snapshot DB file.

    Returns:
        ``SnapshotMetadata`` with byte counts and blob totals.

    Raises:
        FileNotFoundError: If the source SQLite database is missing.
        SnapshotIntegrityError: If ``PRAGMA integrity_check`` fails.
    """
    resolved_data_dir = data_dir.expanduser().resolve()
    resolved_db = (
        db_path.expanduser().resolve()
        if db_path is not None
        else resolved_data_dir / SQLITE_DB_FILENAME
    )
    archive_path.parent.mkdir(parents=True, exist_ok=True)

    staging_root = work_dir or archive_path.parent
    staging_root.mkdir(parents=True, exist_ok=True)
    tmp_db = staging_root / f".snapshot-{os.getpid()}.db"

    user_version = create_sqlite_snapshot(resolved_db, tmp_db)
    db_bytes = tmp_db.stat().st_size

    blobs_dir = resolved_data_dir / BLOBS_DIRNAME
    blob_entries: list[tuple[Path, str]] = []
    if blobs_dir.is_dir():
        for candidate in sorted(blobs_dir.rglob("*")):
            if candidate.is_symlink() or not candidate.is_file():
                continue
            if candidate.name.startswith(".") or candidate.name.endswith(".tmp"):
                continue
            rel_posix = candidate.relative_to(blobs_dir).as_posix()
            blob_entries.append((candidate, f"{BLOBS_DIRNAME}/{rel_posix}"))

    fd, tmp_tar_name = tempfile.mkstemp(
        prefix=f".{archive_path.name}.",
        suffix=".tmp",
        dir=str(archive_path.parent),
    )
    os.close(fd)
    tmp_tar = Path(tmp_tar_name)
    blobs_bytes = 0
    blob_count = 0
    try:
        with tarfile.open(tmp_tar, mode="w") as tf:
            tf.add(tmp_db, arcname=SQLITE_DB_FILENAME, recursive=False)
            for blob_path, arcname in blob_entries:
                try:
                    stat_result = blob_path.stat()
                    tf.add(blob_path, arcname=arcname, recursive=False)
                except FileNotFoundError:
                    # Skip an unreferenced blob deleted concurrently after scan.
                    continue
                blobs_bytes += stat_result.st_size
                blob_count += 1

            manifest = {
                "format_version": ARCHIVE_FORMAT_VERSION,
                "created_at": (
                    datetime.now(timezone.utc)
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z")
                ),
                "db_bytes": db_bytes,
                "blob_count": blob_count,
                "blobs_bytes": blobs_bytes,
                "sqlite_user_version": user_version,
            }
            manifest_bytes = json.dumps(
                manifest, indent=2, sort_keys=True
            ).encode("utf-8")
            manifest_info = tarfile.TarInfo(name=SNAPSHOT_MANIFEST_NAME)
            manifest_info.size = len(manifest_bytes)
            tf.addfile(manifest_info, io.BytesIO(manifest_bytes))

        os.replace(tmp_tar, archive_path)
    except Exception:
        tmp_tar.unlink(missing_ok=True)
        raise
    finally:
        tmp_db.unlink(missing_ok=True)

    return SnapshotMetadata(
        archive_path=archive_path,
        archive_bytes=archive_path.stat().st_size,
        db_bytes=db_bytes,
        blob_count=blob_count,
        blobs_bytes=blobs_bytes,
        user_version=user_version,
    )


def _validate_tar_member(
    member: tarfile.TarInfo,
    dest_root: Path,
) -> Path:
    if member.issym() or member.islnk() or member.isdev():
        raise SnapshotArchiveError(
            f"Refusing unsafe tar entry (link/device): {member.name!r}"
        )
    if not (member.isfile() or member.isdir()):
        raise SnapshotArchiveError(
            f"Refusing unsupported tar entry type: {member.name!r}"
        )

    member_path = Path(member.name)
    if member_path.is_absolute() or ".." in member_path.parts:
        raise SnapshotArchiveError(
            f"Refusing unsafe tar path traversal entry: {member.name!r}"
        )

    resolved_target = (dest_root / member_path).resolve()
    if not resolved_target.is_relative_to(dest_root):
        raise SnapshotArchiveError(
            f"Tar entry escapes output directory: {member.name!r}"
        )
    return resolved_target


def extract_snapshot_archive(
    archive_path: Path,
    output_dir: Path,
) -> RestoredSnapshot:
    """Safely extract a ``.tar`` snapshot and verify its SQLite database.

    Extracts into a sibling temporary staging directory first, verifies
    ``PRAGMA integrity_check`` on ``agenthub.db``, and moves into place
    only when everything succeeds.

    Args:
        archive_path: Path to the decompressed ``.tar`` snapshot file.
        output_dir: Destination directory (must not exist or be empty).

    Returns:
        ``RestoredSnapshot`` describing the verified restored directory.

    Raises:
        SnapshotArchiveError: On unsafe tar entries, non-empty output, or
            missing ``agenthub.db``.
        SnapshotIntegrityError: If restored ``agenthub.db`` fails check.
    """
    dest = output_dir.expanduser().resolve()
    if dest.exists():
        if not dest.is_dir():
            raise SnapshotArchiveError(
                f"Restore destination exists and is not a directory: {dest}"
            )
        if any(dest.iterdir()):
            raise SnapshotArchiveError(
                f"Refusing to overwrite non-empty directory: {dest}. "
                "Specify an empty or new path with --out."
            )

    dest.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(
        tempfile.mkdtemp(prefix=f".restore-{dest.name}-", dir=str(dest.parent))
    ).resolve()
    blob_count = 0
    try:
        with tarfile.open(archive_path, mode="r:*") as tf:
            for member in tf.getmembers():
                target = _validate_tar_member(member, staging_dir)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise SnapshotArchiveError(
                        f"Unable to read tar member payload: {member.name!r}"
                    )
                with extracted, target.open("wb") as out_fh:
                    shutil.copyfileobj(extracted, out_fh)
                if member.name.startswith(f"{BLOBS_DIRNAME}/"):
                    blob_count += 1

        staged_db = staging_dir / SQLITE_DB_FILENAME
        if not staged_db.is_file():
            raise SnapshotArchiveError(
                f"Backup archive does not contain {SQLITE_DB_FILENAME}."
            )
        verify_sqlite_integrity(staged_db)

        if dest.exists():
            dest.rmdir()
        staging_dir.replace(dest)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return RestoredSnapshot(
        output_path=dest,
        db_path=dest / SQLITE_DB_FILENAME,
        blob_count=blob_count,
        is_full_archive=True,
    )
