"""Backup and restore orchestration with structured JSON-line logging."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import shutil
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Final

from agenthub.backup.compressor import CompressionError, compress_file, decompress_file
from agenthub.backup.config import BackupConfig, BackupConfigError
from agenthub.backup.crypto import (
    CryptoError,
    decrypt_file,
    encrypt_file,
    read_private_key_file,
)
from agenthub.backup.drive_client import (
    DriveBackend,
    DriveChecksumError,
    DriveError,
    GoogleDriveClient,
)
from agenthub.backup.retention import (
    apply_retention_policy,
    build_snapshot_filename,
    date_prefix_for,
    month_folder_for,
    select_latest_for_date,
)
from agenthub.backup.snapshot import (
    RestoredSnapshot,
    SnapshotArchiveError,
    SnapshotIntegrityError,
    create_snapshot_archive,
    extract_snapshot_archive,
    verify_sqlite_integrity,
)
from agenthub.backup.state import (
    BackupRunRecord,
    load_backup_state,
    save_backup_state,
)

BACKUP_LOGGER_NAME: Final[str] = "agenthub.backup"
_HASH_CHUNK_BYTES: Final[int] = 1024 * 1024


class RestoreError(RuntimeError):
    """Raised when downloading, decrypting, or restoring a snapshot fails."""


@dataclass(frozen=True)
class BackupRunResult:
    """Outcome of a single backup execution (real upload or dry-run)."""

    status: str
    dry_run: bool
    started_at: str
    finished_at: str
    duration_ms: int
    snapshot_bytes: int
    compressed_bytes: int
    uploaded_bytes: int
    blob_count: int
    encrypted: bool
    file_name: str
    md5_checksum: str
    file_id: str | None = None
    remote_folder: str | None = None
    verified: bool = False
    retention_deleted: int = 0
    retention_failed: int = 0

    def to_dict(self) -> dict[str, object]:
        """Serialize result to a JSON-compatible dictionary."""
        return {
            "status": self.status,
            "dry_run": self.dry_run,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "snapshot_bytes": self.snapshot_bytes,
            "compressed_bytes": self.compressed_bytes,
            "uploaded_bytes": self.uploaded_bytes,
            "blob_count": self.blob_count,
            "encrypted": self.encrypted,
            "file_name": self.file_name,
            "md5_checksum": self.md5_checksum,
            "file_id": self.file_id,
            "remote_folder": self.remote_folder,
            "verified": self.verified,
            "retention_deleted": self.retention_deleted,
            "retention_failed": self.retention_failed,
        }


@dataclass(frozen=True)
class RestoreRunResult:
    """Outcome of restoring a snapshot from Google Drive."""

    target_date: str
    file_id: str
    file_name: str
    downloaded_bytes: int
    md5_checksum: str
    encrypted: bool
    output_path: Path
    db_path: Path
    blob_count: int
    is_full_archive: bool

    def to_dict(self) -> dict[str, object]:
        """Serialize restore outcome to a JSON-compatible dictionary."""
        return {
            "target_date": self.target_date,
            "file_id": self.file_id,
            "file_name": self.file_name,
            "downloaded_bytes": self.downloaded_bytes,
            "md5_checksum": self.md5_checksum,
            "encrypted": self.encrypted,
            "output_path": str(self.output_path),
            "db_path": str(self.db_path),
            "blob_count": self.blob_count,
            "is_full_archive": self.is_full_archive,
        }


def compute_file_md5(path: Path) -> str:
    """Compute lowercase hexadecimal MD5 digest of a file via streaming reads."""
    digest = hashlib.md5()
    with path.open("rb") as fh:
        while chunk := fh.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _utc_iso(dt: datetime | None = None) -> str:
    value = (
        dt.astimezone(timezone.utc)
        if dt is not None
        else datetime.now(timezone.utc)
    )
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _emit_json_log(
    logger: logging.Logger,
    level: int,
    event: str,
    **fields: object,
) -> None:
    payload: dict[str, object] = {
        "ts": _utc_iso(),
        "level": logging.getLevelName(level),
        "event": event,
        **fields,
    }
    logger.log(level, "%s", json.dumps(payload, ensure_ascii=False))


def _classify_error(exc: BaseException) -> str:
    if isinstance(exc, DriveError):
        return exc.error_code
    if isinstance(exc, BackupConfigError):
        return "CONFIG_ERROR"
    if isinstance(exc, SnapshotIntegrityError):
        return "SNAPSHOT_INTEGRITY_ERROR"
    if isinstance(exc, SnapshotArchiveError):
        return "SNAPSHOT_ARCHIVE_ERROR"
    if isinstance(exc, CompressionError):
        return "COMPRESSION_ERROR"
    if isinstance(exc, CryptoError):
        return "CRYPTO_ERROR"
    if isinstance(exc, TimeoutError):
        return "NETWORK_TIMEOUT"
    if isinstance(exc, ConnectionError):
        return "NETWORK_ERROR"
    if isinstance(exc, FileNotFoundError):
        return "FILE_NOT_FOUND"
    if isinstance(exc, OSError):
        return "DISK_IO_ERROR"
    return "BACKUP_ERROR"


def _safe_cleanup_dir(target: Path, allowed_root: Path) -> bool:
    """Delete ``target`` only when it resolves strictly inside ``allowed_root``."""
    try:
        resolved_root = allowed_root.expanduser().resolve()
        resolved_target = target.expanduser().resolve()
    except OSError:
        return False
    if resolved_target == resolved_root:
        return False
    if not resolved_target.is_relative_to(resolved_root):
        return False
    if not resolved_target.exists():
        return True
    try:
        shutil.rmtree(resolved_target)
    except OSError:
        return False
    return True


def _cleanup_pending_dirs(
    pending_dirs: list[str],
    allowed_root: Path,
    logger: logging.Logger,
) -> list[str]:
    remaining: list[str] = []
    for raw_dir in pending_dirs:
        dir_path = Path(raw_dir)
        if not _safe_cleanup_dir(dir_path, allowed_root):
            remaining.append(raw_dir)
            _emit_json_log(
                logger,
                logging.WARNING,
                "backup_tmp_cleanup_skipped",
                path=raw_dir,
            )
    return remaining


def run_backup(
    config: BackupConfig,
    *,
    drive_client: DriveBackend | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    logger: logging.Logger | None = None,
) -> BackupRunResult:
    """Execute one full backup pipeline: snapshot -> zstd -> encrypt -> upload.

    On failure, preserves the run's temporary directory for debugging until
    the next successful backup completes, writes ``status="failed"`` without
    overwriting ``last_success_at``, logs an ``ERROR`` JSON line, and re-raises.

    Args:
        config: Validated backup configuration.
        drive_client: Optional injected Drive client (defaults to
            ``GoogleDriveClient.from_config`` when not ``dry_run``).
        dry_run: When True, create, compress, and (if enabled) encrypt the
            snapshot locally without uploading to Drive or altering state.
        now: Optional local timestamp override for deterministic tests.
        logger: Optional logger receiving structured JSON-line events.

    Returns:
        ``BackupRunResult`` summarizing sizes, checksum, and Drive metadata.
    """
    log = logger or logging.getLogger(BACKUP_LOGGER_NAME)
    config.validate_for_backup(dry_run=dry_run or drive_client is not None)

    run_local_now = now or datetime.now().astimezone()
    started_at = _utc_iso(run_local_now)
    mono_start = time.monotonic()

    tmp_root = config.tmp_dir.expanduser().resolve()
    tmp_root.mkdir(parents=True, exist_ok=True)
    run_tmp_dir = tmp_root / (
        f"run-{run_local_now.strftime('%Y%m%d-%H%M%S')}-"
        f"{secrets.token_hex(4)}"
    )
    run_tmp_dir.mkdir(parents=True, exist_ok=True)

    file_name = build_snapshot_filename(
        run_local_now,
        archive_kind="tar",
        encrypted=config.encrypt,
    )
    month_folder = month_folder_for(run_local_now)
    date_prefix = date_prefix_for(run_local_now)

    snapshot_bytes = 0
    compressed_bytes = 0
    uploaded_bytes = 0

    _emit_json_log(
        log,
        logging.INFO,
        "backup_started",
        dry_run=dry_run,
        file_name=file_name,
        remote_folder=month_folder,
        encrypt=config.encrypt,
    )

    try:
        raw_tar_path = run_tmp_dir / "snapshot.tar"
        snapshot_meta = create_snapshot_archive(
            config.data_dir,
            raw_tar_path,
            db_path=config.db_path,
            work_dir=run_tmp_dir,
        )
        snapshot_bytes = snapshot_meta.archive_bytes

        zst_path = run_tmp_dir / "snapshot.tar.zst"
        compressed_bytes = compress_file(raw_tar_path, zst_path)
        raw_tar_path.unlink(missing_ok=True)

        artifact_path = zst_path
        if config.encrypt:
            enc_path = run_tmp_dir / file_name
            uploaded_bytes = encrypt_file(zst_path, enc_path, config.public_key)
            zst_path.unlink(missing_ok=True)
            artifact_path = enc_path
        else:
            uploaded_bytes = compressed_bytes

        local_md5 = compute_file_md5(artifact_path)

        if dry_run:
            duration_ms = int((time.monotonic() - mono_start) * 1000)
            finished_at = _utc_iso()
            _safe_cleanup_dir(run_tmp_dir, tmp_root)
            result = BackupRunResult(
                status="dry_run",
                dry_run=True,
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=duration_ms,
                snapshot_bytes=snapshot_bytes,
                compressed_bytes=compressed_bytes,
                uploaded_bytes=uploaded_bytes,
                blob_count=snapshot_meta.blob_count,
                encrypted=config.encrypt,
                file_name=file_name,
                md5_checksum=local_md5,
                remote_folder=month_folder,
                verified=False,
            )
            _emit_json_log(
                log,
                logging.INFO,
                "backup_dry_run_complete",
                duration_ms=duration_ms,
                snapshot_bytes=snapshot_bytes,
                compressed_bytes=compressed_bytes,
                uploaded_bytes=uploaded_bytes,
                blob_count=snapshot_meta.blob_count,
                md5_checksum=local_md5,
                file_name=file_name,
            )
            return result

        client = drive_client or GoogleDriveClient.from_config(
            config,
            logger=log,
        )
        uploaded_file = client.upload_snapshot(
            artifact_path,
            year_month=month_folder,
            filename=file_name,
            date_prefix=date_prefix,
            expected_md5=local_md5,
            expected_size=uploaded_bytes,
        )

        duration_ms = int((time.monotonic() - mono_start) * 1000)
        finished_at = _utc_iso()

        state = load_backup_state(config.state_path)
        _safe_cleanup_dir(run_tmp_dir, tmp_root)
        remaining_dirs = _cleanup_pending_dirs(
            state.pending_cleanup_dirs,
            tmp_root,
            log,
        )

        record = BackupRunRecord(
            status="success",
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            snapshot_bytes=snapshot_bytes,
            uploaded_bytes=uploaded_bytes,
            encrypted=config.encrypt,
            file_id=uploaded_file.file_id,
            file_name=uploaded_file.name,
            remote_folder=month_folder,
            md5_checksum=local_md5,
            verified=True,
        )
        save_backup_state(
            config.state_path,
            state.record_success(
                record,
                remaining_cleanup_dirs=remaining_dirs,
            ),
        )

        retention_deleted = 0
        retention_failed = 0
        try:
            retention_res = apply_retention_policy(
                client,
                retention_days=config.retention_days,
                today=run_local_now.date(),
                logger=log,
            )
            retention_deleted = len(retention_res.deleted)
            retention_failed = len(retention_res.failed)
        except Exception as exc:
            _emit_json_log(
                log,
                logging.WARNING,
                "backup_retention_failed",
                error_code=_classify_error(exc),
                error=str(exc),
            )

        _emit_json_log(
            log,
            logging.INFO,
            "backup_succeeded",
            duration_ms=duration_ms,
            snapshot_bytes=snapshot_bytes,
            compressed_bytes=compressed_bytes,
            uploaded_bytes=uploaded_bytes,
            blob_count=snapshot_meta.blob_count,
            file_id=uploaded_file.file_id,
            file_name=uploaded_file.name,
            remote_folder=month_folder,
            md5_checksum=local_md5,
            verified=True,
            retention_deleted=retention_deleted,
            retention_failed=retention_failed,
        )
        return BackupRunResult(
            status="success",
            dry_run=False,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            snapshot_bytes=snapshot_bytes,
            compressed_bytes=compressed_bytes,
            uploaded_bytes=uploaded_bytes,
            blob_count=snapshot_meta.blob_count,
            encrypted=config.encrypt,
            file_name=uploaded_file.name,
            md5_checksum=local_md5,
            file_id=uploaded_file.file_id,
            remote_folder=month_folder,
            verified=True,
            retention_deleted=retention_deleted,
            retention_failed=retention_failed,
        )
    except Exception as exc:
        duration_ms = int((time.monotonic() - mono_start) * 1000)
        finished_at = _utc_iso()
        error_code = _classify_error(exc)
        error_msg = str(exc)

        _emit_json_log(
            log,
            logging.ERROR,
            "backup_failed",
            duration_ms=duration_ms,
            snapshot_bytes=snapshot_bytes,
            uploaded_bytes=uploaded_bytes,
            file_name=file_name,
            remote_folder=month_folder,
            error_code=error_code,
            error=error_msg,
        )

        if not dry_run:
            try:
                state = load_backup_state(config.state_path)
                failed_record = BackupRunRecord(
                    status="failed",
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=duration_ms,
                    snapshot_bytes=snapshot_bytes,
                    uploaded_bytes=uploaded_bytes,
                    encrypted=config.encrypt,
                    file_name=file_name,
                    remote_folder=month_folder,
                    verified=False,
                    error_code=error_code,
                    error=error_msg,
                )
                save_backup_state(
                    config.state_path,
                    state.record_failure(
                        failed_record,
                        preserved_tmp_dir=run_tmp_dir,
                    ),
                )
            except Exception as state_exc:
                _emit_json_log(
                    log,
                    logging.ERROR,
                    "backup_state_save_failed",
                    error=str(state_exc),
                )
        else:
            _safe_cleanup_dir(run_tmp_dir, tmp_root)
        raise


def _resolve_private_key(
    config: BackupConfig,
    *,
    private_key: str | None,
    private_key_path: Path | None,
) -> str:
    if private_key is not None and private_key.strip():
        return private_key.strip()
    if private_key_path is not None:
        return read_private_key_file(private_key_path)
    if config.private_key_path is not None:
        return read_private_key_file(config.private_key_path)
    if config.private_key is not None:
        return config.private_key.get_secret_value()
    raise RestoreError(
        "Snapshot is encrypted, but no decryption private key was provided. "
        "Pass --key-file PATH, or set AGENTHUB_BACKUP_PRIVATE_KEY_PATH or "
        "AGENTHUB_BACKUP_PRIVATE_KEY."
    )


def _assert_safe_restore_target(
    config: BackupConfig,
    target_path: Path,
) -> None:
    resolved_target = target_path.expanduser().resolve()
    live_data_dir = config.data_dir.expanduser().resolve()
    live_db = config.db_path.expanduser().resolve()

    if resolved_target in (live_data_dir, live_db):
        raise RestoreError(
            f"Refusing to restore directly into active AgentHub path: "
            f"{resolved_target}. Restore to a separate directory first, "
            "stop the AgentHub server, and then swap files manually."
        )
    if live_db.is_relative_to(resolved_target):
        raise RestoreError(
            f"Refusing to restore into parent of active database: "
            f"{resolved_target}. Choose a separate --out path."
        )


def restore_backup(
    config: BackupConfig,
    *,
    target_date: str,
    output_path: Path | None = None,
    private_key: str | None = None,
    private_key_path: Path | None = None,
    drive_client: DriveBackend | None = None,
    logger: logging.Logger | None = None,
) -> RestoreRunResult:
    """Download, verify, decrypt, decompress, and verify a Drive backup.

    Never overwrites the active AgentHub database or data directory.

    Args:
        config: Backup configuration (Drive folder + SA credentials).
        target_date: Snapshot date in ``YYYY-MM-DD`` format.
        output_path: Optional target directory (for full ``.tar`` archives)
            or ``.db`` file path (for legacy single-DB snapshots).
        private_key: Optional decryption private key string.
        private_key_path: Optional path to private key file.
        drive_client: Optional injected Drive client (for tests).
        logger: Optional structured logger.

    Returns:
        ``RestoreRunResult`` describing the verified restored files.

    Raises:
        RestoreError: If date is invalid, snapshot not found, target path
            is unsafe, or decryption key is missing.
        DriveChecksumError: If downloaded file MD5 or size mismatches Drive.
        SnapshotIntegrityError: If restored SQLite DB fails integrity check.
    """
    log = logger or logging.getLogger(BACKUP_LOGGER_NAME)
    try:
        parsed_date = date.fromisoformat(target_date.strip())
    except ValueError as exc:
        raise RestoreError(
            f"Invalid --date value: {target_date!r}. Expected YYYY-MM-DD."
        ) from exc

    client = drive_client or GoogleDriveClient.from_config(config, logger=log)
    snapshots = client.list_snapshots()
    selected = select_latest_for_date(snapshots, parsed_date)
    if selected is None:
        raise RestoreError(
            f"No AgentHub backup snapshot found on Google Drive for "
            f"{parsed_date.isoformat()}."
        )

    drive_file, parsed_name = selected
    date_compact = parsed_date.strftime("%Y%m%d")
    if output_path is not None:
        dest = output_path.expanduser().resolve()
    elif parsed_name.archive_kind == "tar":
        dest = (Path.cwd() / f"agenthub-restored-{date_compact}").resolve()
    else:
        dest = (Path.cwd() / f"agenthub-restored-{date_compact}.db").resolve()

    _assert_safe_restore_target(config, dest)

    if parsed_name.archive_kind == "tar" and dest.suffix == ".db":
        raise RestoreError(
            f"Snapshot {drive_file.name} is a full archive (agenthub.db + "
            f"blobs/). Pass a directory path to --out instead of {dest.name}."
        )

    resolved_key: str | None = None
    if parsed_name.encrypted:
        resolved_key = _resolve_private_key(
            config,
            private_key=private_key,
            private_key_path=private_key_path,
        )

    tmp_root = config.tmp_dir.expanduser().resolve()
    tmp_root.mkdir(parents=True, exist_ok=True)
    work_dir = tmp_root / f"restore-{date_compact}-{secrets.token_hex(4)}"
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        downloaded_path = work_dir / drive_file.name
        downloaded_bytes = client.download_file(
            drive_file.file_id,
            downloaded_path,
        )
        local_md5 = compute_file_md5(downloaded_path)

        expected_size = drive_file.size
        expected_md5 = drive_file.md5_checksum.lower()
        if not expected_md5 or expected_size == 0:
            meta = client.get_file_metadata(drive_file.file_id)
            expected_size = meta.size
            expected_md5 = meta.md5_checksum.lower()

        if expected_size and downloaded_bytes != expected_size:
            raise DriveChecksumError(
                f"Downloaded size mismatch for {drive_file.name}: "
                f"expected {expected_size}, got {downloaded_bytes}."
            )
        if expected_md5 and local_md5 != expected_md5:
            raise DriveChecksumError(
                f"Downloaded MD5 mismatch for {drive_file.name}: "
                f"expected {expected_md5}, got {local_md5}."
            )

        compressed_path = downloaded_path
        if resolved_key is not None:
            decrypted_path = work_dir / "decrypted.zst"
            decrypt_file(downloaded_path, decrypted_path, resolved_key)
            compressed_path = decrypted_path

        payload_path = work_dir / (
            "restored.tar" if parsed_name.archive_kind == "tar" else "restored.db"
        )
        decompress_file(compressed_path, payload_path)

        restored: RestoredSnapshot
        if parsed_name.archive_kind == "tar":
            restored = extract_snapshot_archive(payload_path, dest)
        else:
            if dest.exists():
                raise RestoreError(
                    f"Refusing to overwrite existing file: {dest}. "
                    "Choose a new --out path."
                )
            verify_sqlite_integrity(payload_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(payload_path, dest)
            verify_sqlite_integrity(dest)
            restored = RestoredSnapshot(
                output_path=dest,
                db_path=dest,
                blob_count=0,
                is_full_archive=False,
            )

        _emit_json_log(
            log,
            logging.INFO,
            "backup_restore_succeeded",
            target_date=parsed_date.isoformat(),
            file_id=drive_file.file_id,
            file_name=drive_file.name,
            downloaded_bytes=downloaded_bytes,
            md5_checksum=local_md5,
            output_path=str(restored.output_path),
            db_path=str(restored.db_path),
            blob_count=restored.blob_count,
        )
        return RestoreRunResult(
            target_date=parsed_date.isoformat(),
            file_id=drive_file.file_id,
            file_name=drive_file.name,
            downloaded_bytes=downloaded_bytes,
            md5_checksum=local_md5,
            encrypted=parsed_name.encrypted,
            output_path=restored.output_path,
            db_path=restored.db_path,
            blob_count=restored.blob_count,
            is_full_archive=restored.is_full_archive,
        )
    finally:
        _safe_cleanup_dir(work_dir, tmp_root)
