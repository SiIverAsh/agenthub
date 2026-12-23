"""Google Drive API v3 client with resumable upload, MD5 check, and retries."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, TypeVar

import google_auth_httplib2  # type: ignore[import-untyped]
import httplib2  # type: ignore[import-untyped]
from google.oauth2 import service_account  # type: ignore[import-untyped]
from googleapiclient.discovery import build  # type: ignore[import-untyped]
from googleapiclient.errors import HttpError  # type: ignore[import-untyped]
from googleapiclient.http import (  # type: ignore[import-untyped]
    MediaFileUpload,
    MediaIoBaseDownload,
)
from tenacity import (
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from agenthub.backup.config import BackupConfig

DRIVE_SCOPES: Final[tuple[str, ...]] = (
    "https://www.googleapis.com/auth/drive",
)
DRIVE_FOLDER_MIME: Final[str] = "application/vnd.google-apps.folder"
OCTET_STREAM_MIME: Final[str] = "application/octet-stream"
RESUMABLE_CHUNK_BYTES: Final[int] = 8 * 1024 * 1024
DEFAULT_HTTP_TIMEOUT_SECONDS: Final[float] = 60.0
DEFAULT_MAX_ATTEMPTS: Final[int] = 5
DEFAULT_RETRY_BASE_SECONDS: Final[float] = 2.0
DEFAULT_RETRY_MAX_SECONDS: Final[float] = 32.0

_FILE_FIELDS: Final[str] = "id,name,size,md5Checksum,parents,modifiedTime"
_MONTH_FOLDER_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}$")

_T = TypeVar("_T")


class DriveError(RuntimeError):
    """Base error for Google Drive backup operations."""

    error_code: str = "DRIVE_ERROR"


class DrivePermissionError(DriveError):
    """Raised on HTTP 401/403 authentication or folder-sharing failures."""

    error_code: str = "DRIVE_PERMISSION_DENIED"


class DriveNotFoundError(DriveError):
    """Raised on HTTP 404 missing folder or file errors."""

    error_code: str = "DRIVE_NOT_FOUND"


class DriveChecksumError(DriveError):
    """Raised when uploaded Drive file size or MD5 differs from local file."""

    error_code: str = "DRIVE_CHECKSUM_MISMATCH"


@dataclass(frozen=True)
class DriveFile:
    """Metadata for a file stored in Google Drive."""

    file_id: str
    name: str
    size: int
    md5_checksum: str
    parent_id: str = ""
    folder_name: str = ""
    modified_time: str = ""


class DriveBackend(Protocol):
    """Interface implemented by GoogleDriveClient and test fakes."""

    def ensure_month_folder(self, year_month: str) -> str:
        """Find or create a ``YYYY-MM`` subfolder under the backup root."""

    def upload_snapshot(
        self,
        local_path: Path,
        *,
        year_month: str,
        filename: str,
        date_prefix: str,
        expected_md5: str,
        expected_size: int,
    ) -> DriveFile:
        """Upload or overwrite same-day snapshot and verify MD5 + size."""

    def list_snapshots(self) -> list[DriveFile]:
        """List all non-trashed files under the root and month subfolders."""

    def download_file(self, file_id: str, dest_path: Path) -> int:
        """Download a Drive file to ``dest_path`` and return byte count."""

    def get_file_metadata(self, file_id: str) -> DriveFile:
        """Fetch Drive metadata including size and ``md5Checksum``."""

    def delete_file(self, file_id: str) -> None:
        """Permanently delete a Drive file by ID."""


def _escape_drive_query_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _http_error_status(exc: HttpError) -> int:
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    return int(status) if status is not None else 0


def _translate_http_error(exc: HttpError, action: str) -> Exception:
    status = _http_error_status(exc)
    if status == 401:
        return DrivePermissionError(
            f"Google Drive authentication failed (HTTP 401) during {action}. "
            "Check that the Service Account JSON key is valid, the system "
            "clock is accurate, and the Google Drive API is enabled."
        )
    if status == 403:
        raw_content = getattr(exc, "content", b"")
        content_text = (
            raw_content.decode("utf-8", errors="ignore")
            if isinstance(raw_content, (bytes, bytearray))
            else str(raw_content)
        )
        if "storageQuotaExceeded" in content_text:
            return DrivePermissionError(
                f"Google Drive rejected upload (HTTP 403 storageQuotaExceeded) "
                f"during {action}. Service Accounts have 0 GB personal storage "
                "quota in My Drive: place the backup folder inside a Google "
                "Workspace Shared Drive and add the Service Account email as "
                "Content Manager."
            )
        return DrivePermissionError(
            f"Google Drive permission denied (HTTP 403) during {action}. "
            "Verify that the target backup folder is shared with the "
            "Service Account email with Editor permissions."
        )
    if status == 404:
        return DriveNotFoundError(
            f"Google Drive resource not found (HTTP 404) during {action}. "
            "Verify AGENTHUB_BACKUP_DRIVE_FOLDER_ID and sharing settings."
        )
    return exc


def _is_retryable_exception(exc: BaseException) -> bool:
    if isinstance(exc, (DrivePermissionError, DriveNotFoundError)):
        return False
    if isinstance(
        exc,
        (
            DriveChecksumError,
            TimeoutError,
            ConnectionError,
            OSError,
            httplib2.HttpLib2Error,
        ),
    ):
        return True
    if isinstance(exc, HttpError):
        status = _http_error_status(exc)
        return status == 429 or 500 <= status < 600
    return False


def _parse_drive_file(
    raw: dict[str, Any],  # External Google Drive API JSON dict
    *,
    folder_name: str = "",
) -> DriveFile:
    parents = raw.get("parents") or []
    parent_id = str(parents[0]) if parents else ""
    raw_size = raw.get("size")
    size = int(raw_size) if raw_size is not None and str(raw_size).isdigit() else 0
    return DriveFile(
        file_id=str(raw["id"]),
        name=str(raw.get("name", "")),
        size=size,
        md5_checksum=str(raw.get("md5Checksum", "")).lower(),
        parent_id=parent_id,
        folder_name=folder_name,
        modified_time=str(raw.get("modifiedTime", "")),
    )


def _load_service_account_credentials(config: BackupConfig) -> object:
    if config.sa_key_json is not None:
        try:
            info = json.loads(config.sa_key_json.get_secret_value())
        except json.JSONDecodeError as exc:
            raise DrivePermissionError(
                "AGENTHUB_BACKUP_SA_KEY_JSON is not valid JSON."
            ) from exc
        if not isinstance(info, dict):
            raise DrivePermissionError(
                "AGENTHUB_BACKUP_SA_KEY_JSON must be a JSON object."
            )
        return service_account.Credentials.from_service_account_info(
            info,
            scopes=list(DRIVE_SCOPES),
        )
    if config.sa_key_path is not None:
        return service_account.Credentials.from_service_account_file(
            str(config.sa_key_path),
            scopes=list(DRIVE_SCOPES),
        )
    raise DrivePermissionError(
        "Missing Service Account credentials. Configure "
        "AGENTHUB_BACKUP_SA_KEY_PATH or AGENTHUB_BACKUP_SA_KEY_JSON."
    )


class GoogleDriveClient:
    """Google Drive API v3 client tailored for AgentHub backups."""

    def __init__(
        self,
        root_folder_id: str,
        *,
        service: object | None = None,
        credentials: object | None = None,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        chunk_size: int = RESUMABLE_CHUNK_BYTES,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
        retry_max_seconds: float = DEFAULT_RETRY_MAX_SECONDS,
        logger: logging.Logger | None = None,
    ) -> None:
        if not root_folder_id.strip():
            raise ValueError("root_folder_id must be non-empty.")
        self.root_folder_id = root_folder_id.strip()
        self._chunk_size = chunk_size
        self._max_attempts = max_attempts
        self._retry_base_seconds = retry_base_seconds
        self._retry_max_seconds = retry_max_seconds
        self._logger = logger or logging.getLogger(__name__)
        # googleapiclient.discovery builds dynamic Resource objects with no stubs.
        self._service: Any
        if service is not None:
            self._service = service
        else:
            if credentials is None:
                raise ValueError(
                    "Either service or credentials must be provided."
                )
            raw_http = httplib2.Http(timeout=timeout_seconds)
            authed_http = google_auth_httplib2.AuthorizedHttp(
                credentials, http=raw_http
            )
            self._service = build(
                "drive",
                "v3",
                http=authed_http,
                cache_discovery=False,
            )

    @classmethod
    def from_config(
        cls,
        config: BackupConfig,
        *,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        logger: logging.Logger | None = None,
    ) -> GoogleDriveClient:
        """Create a ``GoogleDriveClient`` from validated ``BackupConfig``."""
        config.validate_drive_credentials()
        credentials = _load_service_account_credentials(config)
        return cls(
            root_folder_id=config.drive_folder_id,
            credentials=credentials,
            timeout_seconds=timeout_seconds,
            logger=logger,
        )

    def _run_with_retry(self, action: str, fn: Callable[[], _T]) -> _T:
        retrying = Retrying(
            stop=stop_after_attempt(self._max_attempts),
            wait=wait_exponential(
                multiplier=self._retry_base_seconds,
                min=self._retry_base_seconds,
                max=self._retry_max_seconds,
            ),
            retry=retry_if_exception(_is_retryable_exception),
            reraise=True,
        )

        def _wrapped() -> _T:
            try:
                return fn()
            except HttpError as exc:
                translated = _translate_http_error(exc, action)
                if translated is not exc:
                    raise translated from exc
                raise

        return retrying(_wrapped)

    def ensure_month_folder(self, year_month: str) -> str:
        """Find or create a ``YYYY-MM`` child folder under ``root_folder_id``."""
        escaped_name = _escape_drive_query_literal(year_month)
        escaped_parent = _escape_drive_query_literal(self.root_folder_id)
        query = (
            f"name = '{escaped_name}' "
            f"and mimeType = '{DRIVE_FOLDER_MIME}' "
            f"and '{escaped_parent}' in parents "
            "and trashed = false"
        )

        def _op() -> str:
            resp = (
                self._service.files()
                .list(
                    q=query,
                    fields="files(id,name)",
                    pageSize=5,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            existing = resp.get("files") or []
            if existing:
                return str(existing[0]["id"])
            created = (
                self._service.files()
                .create(
                    body={
                        "name": year_month,
                        "mimeType": DRIVE_FOLDER_MIME,
                        "parents": [self.root_folder_id],
                    },
                    fields="id",
                    supportsAllDrives=True,
                )
                .execute()
            )
            return str(created["id"])

        return self._run_with_retry(f"ensure_month_folder({year_month})", _op)

    def _find_files_by_prefix(
        self,
        folder_id: str,
        prefix: str,
        *,
        folder_name: str,
    ) -> list[DriveFile]:
        # List all files in the YYYY-MM folder (~31 items) and filter in
        # Python to avoid Drive API `name contains` hyphen tokenization quirks.
        candidates = self._list_folder_children(
            folder_id,
            only_folders=False,
            folder_name=folder_name,
        )
        matches = [f for f in candidates if f.name.startswith(prefix)]
        matches.sort(key=lambda item: (item.name, item.modified_time), reverse=True)
        return matches

    def _execute_resumable_request(self, request: Any) -> dict[str, Any]:
        response: dict[str, Any] | None = None
        while response is None:
            _status, response = request.next_chunk()
        return response

    def get_file_metadata(self, file_id: str) -> DriveFile:
        """Fetch Drive metadata for ``file_id`` including MD5 and size."""

        def _op() -> DriveFile:
            raw = (
                self._service.files()
                .get(
                    fileId=file_id,
                    fields=_FILE_FIELDS,
                    supportsAllDrives=True,
                )
                .execute()
            )
            return _parse_drive_file(raw)

        return self._run_with_retry(f"get_file_metadata({file_id})", _op)

    def delete_file(self, file_id: str) -> None:
        """Delete a file from Google Drive with retry on transient errors."""

        def _op() -> None:
            self._service.files().delete(
                fileId=file_id,
                supportsAllDrives=True,
            ).execute()

        self._run_with_retry(f"delete_file({file_id})", _op)

    def upload_snapshot(
        self,
        local_path: Path,
        *,
        year_month: str,
        filename: str,
        date_prefix: str,
        expected_md5: str,
        expected_size: int,
    ) -> DriveFile:
        """Resumable-upload a snapshot, deduplicating same-day files and verifying MD5."""
        if not local_path.is_file():
            raise FileNotFoundError(f"Upload source not found: {local_path}")

        folder_id = self.ensure_month_folder(year_month)
        normalized_md5 = expected_md5.lower()

        def _attempt_upload() -> DriveFile:
            existing = self._find_files_by_prefix(
                folder_id,
                date_prefix,
                folder_name=year_month,
            )
            media = MediaFileUpload(
                str(local_path),
                mimetype=OCTET_STREAM_MIME,
                chunksize=self._chunk_size,
                resumable=True,
            )
            created_new = not existing
            if existing:
                target_id = existing[0].file_id
                request = self._service.files().update(
                    fileId=target_id,
                    body={"name": filename},
                    media_body=media,
                    fields=_FILE_FIELDS,
                    supportsAllDrives=True,
                )
            else:
                request = self._service.files().create(
                    body={"name": filename, "parents": [folder_id]},
                    media_body=media,
                    fields=_FILE_FIELDS,
                    supportsAllDrives=True,
                )

            uploaded_raw = self._execute_resumable_request(request)
            uploaded_id = str(uploaded_raw["id"])

            verified_raw = (
                self._service.files()
                .get(
                    fileId=uploaded_id,
                    fields=_FILE_FIELDS,
                    supportsAllDrives=True,
                )
                .execute()
            )
            verified = _parse_drive_file(verified_raw, folder_name=year_month)
            size_ok = verified.size == expected_size
            md5_ok = verified.md5_checksum == normalized_md5
            if not (size_ok and md5_ok):
                if created_new:
                    try:
                        self._service.files().delete(
                            fileId=uploaded_id,
                            supportsAllDrives=True,
                        ).execute()
                    except Exception:
                        self._logger.warning(
                            "Failed to delete corrupt Drive file %s after "
                            "checksum mismatch",
                            uploaded_id,
                        )
                raise DriveChecksumError(
                    f"Uploaded file verification failed for {filename}: "
                    f"expected size={expected_size} md5={normalized_md5}, "
                    f"got size={verified.size} md5={verified.md5_checksum}"
                )

            # Remove any redundant older duplicates from the same day.
            for duplicate in existing[1:]:
                try:
                    self._service.files().delete(
                        fileId=duplicate.file_id,
                        supportsAllDrives=True,
                    ).execute()
                except Exception:
                    self._logger.warning(
                        "Failed to remove duplicate same-day snapshot %s (%s)",
                        duplicate.name,
                        duplicate.file_id,
                    )

            return verified

        return self._run_with_retry(f"upload_snapshot({filename})", _attempt_upload)

    def _list_folder_children(
        self,
        folder_id: str,
        *,
        only_folders: bool,
        folder_name: str,
    ) -> list[DriveFile]:
        escaped_parent = _escape_drive_query_literal(folder_id)
        mime_clause = (
            f"mimeType = '{DRIVE_FOLDER_MIME}'"
            if only_folders
            else f"mimeType != '{DRIVE_FOLDER_MIME}'"
        )
        query = (
            f"'{escaped_parent}' in parents "
            f"and {mime_clause} "
            "and trashed = false"
        )
        items: list[DriveFile] = []
        page_token: str | None = None
        while True:
            resp = (
                self._service.files()
                .list(
                    q=query,
                    fields=f"nextPageToken,files({_FILE_FIELDS})",
                    pageSize=200,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            for raw in resp.get("files") or []:
                items.append(_parse_drive_file(raw, folder_name=folder_name))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items

    def list_snapshots(self) -> list[DriveFile]:
        """List all backup files in root and ``YYYY-MM`` subfolders."""

        def _op() -> list[DriveFile]:
            collected = self._list_folder_children(
                self.root_folder_id,
                only_folders=False,
                folder_name="",
            )
            subfolders = self._list_folder_children(
                self.root_folder_id,
                only_folders=True,
                folder_name="",
            )
            for subfolder in subfolders:
                if not _MONTH_FOLDER_RE.match(subfolder.name):
                    continue
                collected.extend(
                    self._list_folder_children(
                        subfolder.file_id,
                        only_folders=False,
                        folder_name=subfolder.name,
                    )
                )
            return collected

        return self._run_with_retry("list_snapshots", _op)

    def download_file(self, file_id: str, dest_path: Path) -> int:
        """Download a Drive file atomically to ``dest_path`` with retries."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        def _op() -> int:
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{dest_path.name}.",
                suffix=".tmp",
                dir=str(dest_path.parent),
            )
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                request = self._service.files().get_media(
                    fileId=file_id,
                    supportsAllDrives=True,
                )
                with tmp_path.open("wb") as fh:
                    downloader = MediaIoBaseDownload(
                        fh,
                        request,
                        chunksize=self._chunk_size,
                    )
                    done = False
                    while not done:
                        _status, done = downloader.next_chunk()
                os.replace(tmp_path, dest_path)
                return dest_path.stat().st_size
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

        return self._run_with_retry(f"download_file({file_id})", _op)
