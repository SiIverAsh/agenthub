"""AgentHub Google Drive encrypted backup and restore package."""

from __future__ import annotations

from agenthub.backup.compressor import CompressionError, compress_file, decompress_file
from agenthub.backup.config import BackupConfig, BackupConfigError, parse_schedule_hhmm
from agenthub.backup.crypto import (
    BackupKeyPair,
    CryptoError,
    decrypt_file,
    encrypt_file,
    generate_keypair,
    read_private_key_file,
    write_private_key_file,
)
from agenthub.backup.drive_client import (
    DriveBackend,
    DriveChecksumError,
    DriveError,
    DriveFile,
    DriveNotFoundError,
    DrivePermissionError,
    GoogleDriveClient,
)
from agenthub.backup.retention import (
    ParsedSnapshotName,
    RetentionResult,
    apply_retention_policy,
    build_snapshot_filename,
    parse_snapshot_filename,
    select_expired_backups,
    select_latest_for_date,
)
from agenthub.backup.runner import (
    BackupRunResult,
    RestoreError,
    RestoreRunResult,
    compute_file_md5,
    restore_backup,
    run_backup,
)
from agenthub.backup.scheduler import (
    render_cron_entry,
    render_systemd_service,
    render_systemd_timer,
    seconds_until_next_run,
)
from agenthub.backup.snapshot import (
    RestoredSnapshot,
    SnapshotArchiveError,
    SnapshotIntegrityError,
    SnapshotMetadata,
    create_snapshot_archive,
    create_sqlite_snapshot,
    extract_snapshot_archive,
    verify_sqlite_integrity,
)
from agenthub.backup.state import (
    BackupRunRecord,
    BackupState,
    load_backup_state,
    save_backup_state,
)

__all__ = [
    "BackupConfig",
    "BackupConfigError",
    "BackupKeyPair",
    "BackupRunRecord",
    "BackupRunResult",
    "BackupState",
    "CompressionError",
    "CryptoError",
    "DriveBackend",
    "DriveChecksumError",
    "DriveError",
    "DriveFile",
    "DriveNotFoundError",
    "DrivePermissionError",
    "GoogleDriveClient",
    "ParsedSnapshotName",
    "RestoreError",
    "RestoreRunResult",
    "RestoredSnapshot",
    "RetentionResult",
    "SnapshotArchiveError",
    "SnapshotIntegrityError",
    "SnapshotMetadata",
    "apply_retention_policy",
    "build_snapshot_filename",
    "compress_file",
    "compute_file_md5",
    "create_snapshot_archive",
    "create_sqlite_snapshot",
    "decompress_file",
    "decrypt_file",
    "encrypt_file",
    "extract_snapshot_archive",
    "generate_keypair",
    "load_backup_state",
    "parse_schedule_hhmm",
    "parse_snapshot_filename",
    "read_private_key_file",
    "render_cron_entry",
    "render_systemd_service",
    "render_systemd_timer",
    "restore_backup",
    "run_backup",
    "save_backup_state",
    "seconds_until_next_run",
    "select_expired_backups",
    "select_latest_for_date",
    "verify_sqlite_integrity",
    "write_private_key_file",
]
