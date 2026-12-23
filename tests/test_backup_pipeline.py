"""Integration & fault tests for backup runner, Drive client, restore, and CLI."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from googleapiclient.errors import HttpError

from agenthub.backup.config import BackupConfig
from agenthub.backup.crypto import generate_keypair, write_private_key_file
from agenthub.backup.drive_client import (
    DriveChecksumError,
    DriveFile,
    DrivePermissionError,
    GoogleDriveClient,
)
from agenthub.backup.runner import (
    RestoreError,
    compute_file_md5,
    restore_backup,
    run_backup,
)
from agenthub.backup.state import load_backup_state
from agenthub.cli import main as cli_main
from agenthub.storage.sqlite_store import SQLiteStore


class InMemoryDriveBackend:
    """In-memory DriveBackend fake supporting folders, dedup, and fault injection."""

    def __init__(self) -> None:
        self.folders: dict[str, str] = {}
        self.files: dict[str, DriveFile] = {}
        self.payloads: dict[str, bytes] = {}
        self._seq: int = 0
        self.fail_upload_exc: Exception | None = None
        self.fail_delete_ids: set[str] = set()
        self.corrupt_download_ids: set[str] = set()

    def ensure_month_folder(self, year_month: str) -> str:
        if year_month not in self.folders:
            self._seq += 1
            self.folders[year_month] = f"fld_{self._seq}"
        return self.folders[year_month]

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
        if self.fail_upload_exc is not None:
            raise self.fail_upload_exc
        folder_id = self.ensure_month_folder(year_month)
        raw = local_path.read_bytes()
        actual_md5 = hashlib.md5(raw).hexdigest().lower()
        assert len(raw) == expected_size
        assert actual_md5 == expected_md5.lower()

        existing_id: str | None = None
        for fid, df in self.files.items():
            if df.folder_name == year_month and df.name.startswith(date_prefix):
                existing_id = fid
                break

        if existing_id is None:
            self._seq += 1
            file_id = f"file_{self._seq}"
        else:
            file_id = existing_id

        df = DriveFile(
            file_id=file_id,
            name=filename,
            size=len(raw),
            md5_checksum=actual_md5,
            parent_id=folder_id,
            folder_name=year_month,
            modified_time="2026-12-09T03:00:00Z",
        )
        self.files[file_id] = df
        self.payloads[file_id] = raw
        return df

    def list_snapshots(self) -> list[DriveFile]:
        return list(self.files.values())

    def download_file(self, file_id: str, dest_path: Path) -> int:
        raw = self.payloads[file_id]
        if file_id in self.corrupt_download_ids:
            raw = raw[:-1] + bytes([raw[-1] ^ 0xFF])
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(raw)
        return len(raw)

    def get_file_metadata(self, file_id: str) -> DriveFile:
        return self.files[file_id]

    def delete_file(self, file_id: str) -> None:
        if file_id in self.fail_delete_ids:
            raise RuntimeError(f"Simulated delete failure for {file_id}")
        self.files.pop(file_id, None)
        self.payloads.pop(file_id, None)


def _make_http_error(status: int, reason: str = "err") -> HttpError:
    class _FakeResp:
        def __init__(self) -> None:
            self.status = status
            self.reason = reason

    body = b'{"error":{"message":"boom"}}'
    return HttpError(_FakeResp(), body)  # type: ignore[arg-type]


def test_end_to_end_backup_dedup_retention_and_restore(tmp_path: Path) -> None:
    data_dir = tmp_path / "server_data"
    store = SQLiteStore(data_dir)
    store.seed_demo_paper_draft()
    orig_s3 = store.get_node_detail("demo_s3")

    kp = generate_keypair()
    drive = InMemoryDriveBackend()

    # Seed an expired snapshot (>90 days old) and a recent snapshot.
    drive.files["old_1"] = DriveFile(
        "old_1",
        "agenthub-20260801-030000.tar.zst.enc",
        128,
        "deadbeef",
        parent_id="fld_old",
        folder_name="2026-08",
    )
    drive.payloads["old_1"] = b"old"

    cfg = BackupConfig(
        enabled=True,
        drive_folder_id="root_folder",
        retention_days=90,
        encrypt=True,
        public_key=kp.public_key,
        tmp_dir=tmp_path / "tmp",
        data_dir=data_dir,
    )

    t1 = datetime(2026, 12, 9, 3, 0, 0, tzinfo=timezone.utc)
    res1 = run_backup(cfg, drive_client=drive, now=t1)
    assert res1.status == "success"
    assert res1.verified is True
    assert res1.retention_deleted == 1
    assert "old_1" not in drive.files

    # Second run on the same day updates in place (no duplicate files).
    t2 = datetime(2026, 12, 9, 15, 30, 0, tzinfo=timezone.utc)
    res2 = run_backup(cfg, drive_client=drive, now=t2)
    assert res2.file_id == res1.file_id
    assert len(drive.files) == 1
    assert res2.file_name == "agenthub-20261209-153000.tar.zst.enc"

    # State file updated cleanly.
    state = load_backup_state(cfg.state_path)
    assert state.last_status == "success"
    assert state.last_file_id == res2.file_id
    assert state.last_verified is True
    assert state.pending_cleanup_dirs == []

    # Restore to a separate output directory and verify DB + blobs + dirty patch.
    restored_out = tmp_path / "restored_20261209"
    restored = restore_backup(
        cfg,
        target_date="2026-12-09",
        output_path=restored_out,
        private_key=kp.private_key,
        drive_client=drive,
    )
    assert restored.output_path == restored_out.resolve()
    assert restored.blob_count == res2.blob_count
    restored_store = SQLiteStore(restored_out)
    restored_s3 = restored_store.get_node_detail("demo_s3")
    assert restored_s3.dirty_patch == orig_s3.dirty_patch
    assert restored_s3.transcript == orig_s3.transcript


def test_failure_preserves_tmp_and_watermark_until_next_success(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data_dir = tmp_path / "server_data"
    SQLiteStore(data_dir).seed_demo_paper_draft()
    kp = generate_keypair()
    drive = InMemoryDriveBackend()
    cfg = BackupConfig(
        enabled=True,
        drive_folder_id="root_folder",
        encrypt=True,
        public_key=kp.public_key,
        tmp_dir=tmp_path / "tmp",
        data_dir=data_dir,
    )

    t1 = datetime(2026, 12, 8, 3, 0, 0, tzinfo=timezone.utc)
    run_backup(cfg, drive_client=drive, now=t1)
    first_success_at = load_backup_state(cfg.state_path).last_success_at
    assert first_success_at is not None

    # Inject upload failure on day 2.
    drive.fail_upload_exc = RuntimeError("Network unreachable")
    t2 = datetime(2026, 12, 9, 3, 0, 0, tzinfo=timezone.utc)
    with caplog.at_level(logging.INFO, logger="agenthub.backup"):
        with pytest.raises(RuntimeError, match="Network unreachable"):
            run_backup(cfg, drive_client=drive, now=t2)

    failed_state = load_backup_state(cfg.state_path)
    assert failed_state.last_status == "failed"
    assert failed_state.last_success_at == first_success_at
    assert len(failed_state.pending_cleanup_dirs) == 1
    preserved_dir = Path(failed_state.pending_cleanup_dirs[0])
    assert preserved_dir.is_dir()

    # Verify structured ERROR JSON log was emitted.
    error_events = [
        json.loads(rec.getMessage())
        for rec in caplog.records
        if rec.levelno == logging.ERROR
    ]
    assert any(ev["event"] == "backup_failed" for ev in error_events)

    # Next successful run cleans up the preserved failed temp dir.
    drive.fail_upload_exc = None
    t3 = datetime(2026, 12, 10, 3, 0, 0, tzinfo=timezone.utc)
    run_backup(cfg, drive_client=drive, now=t3)
    recovered_state = load_backup_state(cfg.state_path)
    assert recovered_state.last_status == "success"
    assert recovered_state.pending_cleanup_dirs == []
    assert not preserved_dir.exists()


def test_retention_delete_error_warns_without_failing_backup(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data_dir = tmp_path / "data"
    SQLiteStore(data_dir).seed_demo_paper_draft()
    drive = InMemoryDriveBackend()
    drive.files["old_locked"] = DriveFile(
        "old_locked",
        "agenthub-20260101-030000.tar.zst",
        50,
        "abcd",
        folder_name="2026-01",
    )
    drive.payloads["old_locked"] = b"x"
    drive.fail_delete_ids.add("old_locked")

    cfg = BackupConfig(
        enabled=True,
        drive_folder_id="root",
        encrypt=False,
        retention_days=90,
        tmp_dir=tmp_path / "tmp",
        data_dir=data_dir,
    )
    with caplog.at_level(logging.WARNING, logger="agenthub.backup"):
        res = run_backup(
            cfg,
            drive_client=drive,
            now=datetime(2026, 12, 9, 3, 0, 0, tzinfo=timezone.utc),
        )
    assert res.status == "success"
    assert res.retention_failed == 1
    assert any(
        "backup_retention_delete_failed" in rec.getMessage()
        for rec in caplog.records
    )


def test_restore_refuses_active_data_dir_and_detects_corrupt_download(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "live"
    SQLiteStore(data_dir).seed_demo_paper_draft()
    drive = InMemoryDriveBackend()
    cfg = BackupConfig(
        enabled=True,
        drive_folder_id="root",
        encrypt=False,
        tmp_dir=tmp_path / "tmp",
        data_dir=data_dir,
    )
    res = run_backup(
        cfg,
        drive_client=drive,
        now=datetime(2026, 12, 9, 3, 0, 0, tzinfo=timezone.utc),
    )

    with pytest.raises(RestoreError, match="active AgentHub path"):
        restore_backup(
            cfg,
            target_date="2026-12-09",
            output_path=data_dir,
            drive_client=drive,
        )

    assert res.file_id is not None
    drive.corrupt_download_ids.add(res.file_id)
    with pytest.raises(DriveChecksumError, match="MD5 mismatch"):
        restore_backup(
            cfg,
            target_date="2026-12-09",
            output_path=tmp_path / "safe_out",
            drive_client=drive,
        )


def test_google_drive_client_retry_and_403_no_retry(tmp_path: Path) -> None:
    """Verify 503/MD5 retries work while 403 fails immediately without retry."""
    sample = tmp_path / "sample.tar.zst.enc"
    sample.write_bytes(b"encrypted-bytes-12345")
    sample_md5 = compute_file_md5(sample)
    sample_size = sample.stat().st_size

    # Case 1: 403 permission error must fail fast with 1 attempt only.
    calls_403 = {"list": 0}

    class _Req403:
        def execute(self) -> dict[str, Any]:
            calls_403["list"] += 1
            raise _make_http_error(403, "Forbidden")

    class _Files403:
        def list(self, **_kwargs: Any) -> _Req403:
            return _Req403()

    class _Service403:
        def files(self) -> _Files403:
            return _Files403()

    client_403 = GoogleDriveClient(
        "root_fld",
        service=_Service403(),
        retry_base_seconds=0.0,
        retry_max_seconds=0.0,
    )
    with pytest.raises(DrivePermissionError, match="Editor"):
        client_403.ensure_month_folder("2026-12")
    assert calls_403["list"] == 1

    # Case 2: Resumable upload hits 503 once, then checksum mismatch once
    # (deleting residual file), then succeeds on attempt 3!
    state = {"upload_attempts": 0, "deleted": [], "create_calls": 0}

    class _ExecReq:
        def __init__(self, fn: Any) -> None:
            self._fn = fn

        def execute(self) -> Any:
            return self._fn()

    class _ResumableReq:
        def __init__(self, attempt: int) -> None:
            self._attempt = attempt
            self._chunks = 0

        def next_chunk(self) -> tuple[None, dict[str, Any] | None]:
            self._chunks += 1
            if self._attempt == 1:
                raise _make_http_error(503, "Service Unavailable")
            if self._chunks == 1:
                return None, None
            return None, {"id": f"uploaded_{self._attempt}"}

    class _FilesRetry:
        def list(self, **kwargs: Any) -> _ExecReq:
            q = kwargs.get("q", "")
            if "mimeType = 'application/vnd.google-apps.folder'" in q:
                return _ExecReq(lambda: {"files": [{"id": "m_fld", "name": "2026-12"}]})
            return _ExecReq(lambda: {"files": []})

        def create(self, **_kwargs: Any) -> _ResumableReq:
            state["upload_attempts"] += 1
            state["create_calls"] += 1
            return _ResumableReq(state["upload_attempts"])

        def get(self, **kwargs: Any) -> _ExecReq:
            fid = kwargs["fileId"]
            if fid == "uploaded_2":
                # Simulate corrupted upload checksum -> must delete & retry.
                return _ExecReq(
                    lambda: {
                        "id": fid,
                        "name": sample.name,
                        "size": str(sample_size),
                        "md5Checksum": "0" * 32,
                    }
                )
            return _ExecReq(
                lambda: {
                    "id": fid,
                    "name": sample.name,
                    "size": str(sample_size),
                    "md5Checksum": sample_md5,
                }
            )

        def delete(self, **kwargs: Any) -> _ExecReq:
            fid = kwargs["fileId"]
            return _ExecReq(lambda: state["deleted"].append(fid))

    class _ServiceRetry:
        def files(self) -> _FilesRetry:
            return _FilesRetry()

    client_retry = GoogleDriveClient(
        "root_fld",
        service=_ServiceRetry(),
        retry_base_seconds=0.0,
        retry_max_seconds=0.0,
    )
    uploaded = client_retry.upload_snapshot(
        sample,
        year_month="2026-12",
        filename=sample.name,
        date_prefix="agenthub-20261209-",
        expected_md5=sample_md5,
        expected_size=sample_size,
    )
    assert uploaded.file_id == "uploaded_3"
    assert state["upload_attempts"] == 3
    assert state["deleted"] == ["uploaded_2"]


def test_cli_backup_commands_and_legacy_export_compat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir = tmp_path / "cli_data"
    SQLiteStore(data_dir).seed_demo_paper_draft()
    key_file = tmp_path / "local.key"

    # 1. keygen
    rc = cli_main.main(["backup", "keygen", "--out-private", str(key_file)])
    assert rc == 0
    out = capsys.readouterr().out
    pub_prefix = "AGENTHUB_BACKUP_PUBLIC_KEY="
    pub_line = next(line for line in out.splitlines() if line.startswith(pub_prefix))
    pub_key = pub_line.split("=", 1)[1].strip()
    assert key_file.is_file()

    # 2. now --if-enabled skips cleanly when disabled
    monkeypatch.setenv("AGENTHUB_BACKUP_ENABLED", "false")
    monkeypatch.setenv("AGENTHUB_BACKUP_PUBLIC_KEY", pub_key)
    monkeypatch.setenv("AGENTHUB_BACKUP_TMP_DIR", str(tmp_path / "tmp"))
    rc = cli_main.main(
        ["backup", "now", "--if-enabled", "--data-dir", str(data_dir), "--json"]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["status"] == "skipped"

    # 3. now --dry-run creates + compresses + encrypts locally
    rc = cli_main.main(
        ["backup", "now", "--dry-run", "--data-dir", str(data_dir), "--json"]
    )
    assert rc == 0
    dry_res = json.loads(capsys.readouterr().out)
    assert dry_res["status"] == "dry_run"
    assert dry_res["encrypted"] is True
    assert dry_res["uploaded_bytes"] > 0

    # 4. status --json works
    rc = cli_main.main(["backup", "status", "--data-dir", str(data_dir), "--json"])
    assert rc == 0
    status_res = json.loads(capsys.readouterr().out)
    assert status_res["last_status"] == "idle"

    # 5. schedule --format cron works
    rc = cli_main.main(
        ["backup", "schedule", "--format", "cron", "--schedule", "04:30"]
    )
    assert rc == 0
    assert "30 4 * * *" in capsys.readouterr().out

    # 6. Legacy positional `aghub backup <dest.tar.gz>` remains compatible
    legacy_out = tmp_path / "legacy.tar.gz"
    rc = cli_main.main(["backup", str(legacy_out), "--data-dir", str(data_dir)])
    assert rc == 0
    assert legacy_out.is_file()


def test_cli_backup_now_and_restore_with_key_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir = tmp_path / "live_data"
    SQLiteStore(data_dir).seed_demo_paper_draft()
    kp = generate_keypair()
    key_file = tmp_path / "offline.key"
    write_private_key_file(key_file, kp)
    drive = InMemoryDriveBackend()

    sa_file = tmp_path / "sa.json"
    sa_file.write_text('{"type": "service_account"}', encoding="utf-8")

    monkeypatch.setenv("AGENTHUB_BACKUP_ENABLED", "true")
    monkeypatch.setenv("AGENTHUB_BACKUP_DRIVE_FOLDER_ID", "root_fld")
    monkeypatch.setenv("AGENTHUB_BACKUP_SA_KEY_PATH", str(sa_file))
    monkeypatch.setenv("AGENTHUB_BACKUP_PUBLIC_KEY", kp.public_key)
    monkeypatch.setenv("AGENTHUB_BACKUP_TMP_DIR", str(tmp_path / "tmp"))

    import agenthub.backup.runner as runner_mod

    monkeypatch.setattr(
        runner_mod.GoogleDriveClient,
        "from_config",
        classmethod(lambda cls, config, **kwargs: drive),
    )

    rc = cli_main.main(["backup", "now", "--data-dir", str(data_dir), "--json"])
    assert rc == 0
    now_res = json.loads(capsys.readouterr().out)
    assert now_res["status"] == "success"
    today_str = now_res["file_name"].split("-")[1]
    iso_date = f"{today_str[:4]}-{today_str[4:6]}-{today_str[6:8]}"

    restore_out = tmp_path / "restored_cli"
    rc = cli_main.main(
        [
            "backup",
            "restore",
            "--date",
            iso_date,
            "--out",
            str(restore_out),
            "--key-file",
            str(key_file),
            "--data-dir",
            str(data_dir),
            "--json",
        ]
    )
    assert rc == 0
    restored_json = json.loads(capsys.readouterr().out)
    assert restored_json["blob_count"] > 0
    assert SQLiteStore(restore_out).stats()["nodes"] == 5
