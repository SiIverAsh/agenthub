"""Configuration model and environment loader for Google Drive backups."""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from agenthub.config import DEFAULT_DATA_DIR, load_client_config

DEFAULT_BACKUP_SCHEDULE: Final[str] = "03:00"
DEFAULT_RETENTION_DAYS: Final[int] = 90
DEFAULT_STATE_FILENAME: Final[str] = "backup_state.json"
DEFAULT_TMP_SUBDIR: Final[str] = "agenthub-backup"

_SCHEDULE_RE: Final[re.Pattern[str]] = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_TRUE_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})


class BackupConfigError(ValueError):
    """Raised when backup configuration is missing or invalid."""


def _parse_env_bool(name: str, raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise BackupConfigError(
        f"Invalid boolean value for {name}: {raw!r}. "
        "Use true/false (or 1/0)."
    )


def _parse_env_int(
    name: str,
    raw: str | None,
    default: int,
    *,
    minimum: int = 1,
) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise BackupConfigError(
            f"Invalid integer value for {name}: {raw!r}."
        ) from exc
    if value < minimum:
        raise BackupConfigError(
            f"Invalid value for {name}: {value}. Must be >= {minimum}."
        )
    return value


def parse_schedule_hhmm(raw: str) -> tuple[int, int]:
    """Validate and parse a 24-hour HH:MM schedule string.

    Args:
        raw: Time string in 24-hour ``HH:MM`` format.

    Returns:
        Tuple of ``(hour, minute)``.

    Raises:
        BackupConfigError: If ``raw`` is not a valid 24-hour time.
    """
    cleaned = raw.strip()
    match = _SCHEDULE_RE.match(cleaned)
    if not match:
        raise BackupConfigError(
            f"Invalid AGENTHUB_BACKUP_SCHEDULE: {raw!r}. "
            "Expected 24-hour HH:MM format (e.g. '03:00')."
        )
    return int(match.group(1)), int(match.group(2))


class BackupConfig(BaseModel):
    """Validated configuration for AgentHub Google Drive backups."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    schedule: str = DEFAULT_BACKUP_SCHEDULE
    drive_folder_id: str = ""
    sa_key_path: Path | None = None
    sa_key_json: SecretStr | None = None
    retention_days: int = Field(default=DEFAULT_RETENTION_DAYS, ge=1)
    encrypt: bool = True
    public_key: str = ""
    private_key: SecretStr | None = None
    private_key_path: Path | None = None
    tmp_dir: Path = Field(
        default_factory=lambda: Path(tempfile.gettempdir()) / DEFAULT_TMP_SUBDIR
    )
    data_dir: Path = DEFAULT_DATA_DIR
    db_path_override: Path | None = None
    state_path_override: Path | None = None

    @property
    def db_path(self) -> Path:
        """Return the SQLite database path to snapshot."""
        if self.db_path_override is not None:
            return self.db_path_override
        return self.data_dir / "agenthub.db"

    @property
    def state_path(self) -> Path:
        """Return the JSON state file path."""
        if self.state_path_override is not None:
            return self.state_path_override
        return self.data_dir / DEFAULT_STATE_FILENAME

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        data_dir: Path | str | None = None,
        strict: bool = False,
    ) -> BackupConfig:
        """Load backup configuration from environment variables.

        Args:
            env: Optional mapping overriding ``os.environ`` (for tests).
            data_dir: Optional CLI ``--data-dir`` override.
            strict: When True and ``enabled`` is True, validate all
                required Drive and encryption settings immediately.

        Returns:
            Populated ``BackupConfig`` instance.

        Raises:
            BackupConfigError: When any value is malformed or missing
                under ``strict=True``.
        """
        source: Mapping[str, str] = os.environ if env is None else env

        enabled = _parse_env_bool(
            "AGENTHUB_BACKUP_ENABLED",
            source.get("AGENTHUB_BACKUP_ENABLED"),
            default=False,
        )
        schedule = (
            source.get("AGENTHUB_BACKUP_SCHEDULE") or DEFAULT_BACKUP_SCHEDULE
        ).strip()
        parse_schedule_hhmm(schedule)

        retention_days = _parse_env_int(
            "AGENTHUB_BACKUP_RETENTION_DAYS",
            source.get("AGENTHUB_BACKUP_RETENTION_DAYS"),
            default=DEFAULT_RETENTION_DAYS,
            minimum=1,
        )
        encrypt = _parse_env_bool(
            "AGENTHUB_BACKUP_ENCRYPT",
            source.get("AGENTHUB_BACKUP_ENCRYPT"),
            default=True,
        )

        drive_folder_id = (
            source.get("AGENTHUB_BACKUP_DRIVE_FOLDER_ID") or ""
        ).strip()

        raw_sa_path = (source.get("AGENTHUB_BACKUP_SA_KEY_PATH") or "").strip()
        sa_key_path = Path(raw_sa_path).expanduser() if raw_sa_path else None

        raw_sa_json = (source.get("AGENTHUB_BACKUP_SA_KEY_JSON") or "").strip()
        sa_key_json = SecretStr(raw_sa_json) if raw_sa_json else None

        public_key = (
            source.get("AGENTHUB_BACKUP_PUBLIC_KEY")
            or source.get("AGENTHUB_BACKUP_AGE_PUBLIC_KEY")
            or ""
        ).strip()

        raw_priv_key = (source.get("AGENTHUB_BACKUP_PRIVATE_KEY") or "").strip()
        private_key = SecretStr(raw_priv_key) if raw_priv_key else None

        raw_priv_path = (
            source.get("AGENTHUB_BACKUP_PRIVATE_KEY_PATH") or ""
        ).strip()
        private_key_path = (
            Path(raw_priv_path).expanduser() if raw_priv_path else None
        )

        raw_tmp_dir = (source.get("AGENTHUB_BACKUP_TMP_DIR") or "").strip()
        tmp_dir = (
            Path(raw_tmp_dir).expanduser()
            if raw_tmp_dir
            else Path(tempfile.gettempdir()) / DEFAULT_TMP_SUBDIR
        )

        raw_db_path = (source.get("AGENTHUB_DB_PATH") or "").strip()
        db_path_override = (
            Path(raw_db_path).expanduser() if raw_db_path else None
        )

        resolved_data_dir = _resolve_data_dir(
            source,
            explicit_data_dir=data_dir,
            db_path_override=db_path_override,
        )

        raw_state_path = (
            source.get("AGENTHUB_BACKUP_STATE_PATH") or ""
        ).strip()
        state_path_override = (
            Path(raw_state_path).expanduser() if raw_state_path else None
        )

        config = cls(
            enabled=enabled,
            schedule=schedule,
            drive_folder_id=drive_folder_id,
            sa_key_path=sa_key_path,
            sa_key_json=sa_key_json,
            retention_days=retention_days,
            encrypt=encrypt,
            public_key=public_key,
            private_key=private_key,
            private_key_path=private_key_path,
            tmp_dir=tmp_dir,
            data_dir=resolved_data_dir,
            db_path_override=db_path_override,
            state_path_override=state_path_override,
        )
        if strict and config.enabled:
            config.validate_for_backup(dry_run=False)
        return config

    def validate_drive_credentials(self) -> None:
        """Validate that Google Drive folder and SA credentials are set.

        Raises:
            BackupConfigError: If folder ID or SA credentials are absent.
        """
        if not self.drive_folder_id:
            raise BackupConfigError(
                "Missing required AGENTHUB_BACKUP_DRIVE_FOLDER_ID. "
                "Set it to the target Google Drive folder ID."
            )
        if self.sa_key_path is None and self.sa_key_json is None:
            raise BackupConfigError(
                "Missing Google Service Account credentials. "
                "Set AGENTHUB_BACKUP_SA_KEY_PATH (recommended) or "
                "AGENTHUB_BACKUP_SA_KEY_JSON."
            )
        if self.sa_key_path is not None and not self.sa_key_path.is_file():
            raise BackupConfigError(
                f"Service Account key file not found: {self.sa_key_path}. "
                "Check AGENTHUB_BACKUP_SA_KEY_PATH and file permissions."
            )

    def validate_for_backup(self, *, dry_run: bool = False) -> None:
        """Validate settings required to execute a backup run.

        Args:
            dry_run: When True, skip Drive folder and credential checks.

        Raises:
            BackupConfigError: If any required backup setting is missing.
        """
        if self.encrypt and not self.public_key:
            raise BackupConfigError(
                "Encryption is enabled (AGENTHUB_BACKUP_ENCRYPT=true) "
                "but AGENTHUB_BACKUP_PUBLIC_KEY is not set. "
                "Run `aghub backup keygen` to generate a keypair, "
                "or set AGENTHUB_BACKUP_ENCRYPT=false."
            )
        if not dry_run:
            self.validate_drive_credentials()


def _resolve_data_dir(
    env: Mapping[str, str],
    *,
    explicit_data_dir: Path | str | None,
    db_path_override: Path | None,
) -> Path:
    if explicit_data_dir is not None:
        return Path(explicit_data_dir).expanduser().resolve()
    raw_env_data_dir = (env.get("AGENTHUB_DATA_DIR") or "").strip()
    if raw_env_data_dir:
        return Path(raw_env_data_dir).expanduser().resolve()
    if db_path_override is not None:
        return db_path_override.expanduser().resolve().parent
    if env is os.environ:
        return load_client_config().data_dir.expanduser().resolve()
    return DEFAULT_DATA_DIR.expanduser().resolve()
