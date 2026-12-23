"""Unit tests for backup config, snapshot, compression, crypto, retention, scheduler."""

from __future__ import annotations

import os
import stat
import tarfile
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from agenthub.backup.compressor import (
    CompressionError,
    compress_file,
    decompress_file,
)
from agenthub.backup.config import BackupConfig, BackupConfigError
from agenthub.backup.crypto import (
    CryptoError,
    decrypt_file,
    encrypt_file,
    generate_keypair,
    read_private_key_file,
    write_private_key_file,
)
from agenthub.backup.drive_client import DriveFile
from agenthub.backup.retention import (
    build_snapshot_filename,
    parse_snapshot_filename,
    select_expired_backups,
    select_latest_for_date,
)
from agenthub.backup.scheduler import (
    render_cron_entry,
    render_systemd_service,
    render_systemd_timer,
    seconds_until_next_run,
)
from agenthub.backup.snapshot import (
    SnapshotArchiveError,
    SnapshotIntegrityError,
    create_snapshot_archive,
    extract_snapshot_archive,
    verify_sqlite_integrity,
)
from agenthub.storage.sqlite_store import SQLiteStore


def test_snapshot_archive_roundtrip_preserves_db_and_blobs(tmp_path: Path) -> None:
    data_dir = tmp_path / "live_data"
    store = SQLiteStore(data_dir)
    store.seed_demo_paper_draft()
    orig_detail = store.get_node_detail("demo_s3")
    assert orig_detail.dirty_patch is not None
    assert len(orig_detail.transcript) == 2

    archive_path = tmp_path / "snap.tar"
    meta = create_snapshot_archive(data_dir, archive_path)
    assert meta.archive_bytes > 0
    assert meta.db_bytes > 0
    assert meta.blob_count > 0

    restored_dir = tmp_path / "restored"
    restored = extract_snapshot_archive(archive_path, restored_dir)
    assert restored.db_path == restored_dir / "agenthub.db"
    assert restored.blob_count == meta.blob_count

    restored_store = SQLiteStore(restored_dir)
    restored_detail = restored_store.get_node_detail("demo_s3")
    assert restored_detail.dirty_patch == orig_detail.dirty_patch
    assert restored_detail.transcript == orig_detail.transcript


def test_verify_sqlite_integrity_rejects_corrupt_file(tmp_path: Path) -> None:
    bad_db = tmp_path / "corrupt.db"
    bad_db.write_bytes(b"not a valid sqlite database file at all")
    with pytest.raises(SnapshotIntegrityError):
        verify_sqlite_integrity(bad_db)


def test_extract_snapshot_archive_blocks_path_traversal(tmp_path: Path) -> None:
    evil_tar = tmp_path / "evil.tar"
    payload = tmp_path / "x.txt"
    payload.write_text("pwn", encoding="utf-8")
    with tarfile.open(evil_tar, "w") as tf:
        tf.add(payload, arcname="../escape.txt")

    with pytest.raises(SnapshotArchiveError, match="traversal"):
        extract_snapshot_archive(evil_tar, tmp_path / "out")


@pytest.mark.parametrize(
    "content",
    [b"", b"hello agenthub", os.urandom(256 * 1024)],
)
def test_zstd_compress_decompress_roundtrip(tmp_path: Path, content: bytes) -> None:
    src = tmp_path / "input.bin"
    zst = tmp_path / "input.bin.zst"
    out = tmp_path / "output.bin"
    src.write_bytes(content)

    comp_size = compress_file(src, zst)
    assert comp_size > 0
    decomp_size = decompress_file(zst, out)
    assert decomp_size == len(content)
    assert out.read_bytes() == content


def test_zstd_decompress_raises_on_corrupt_input(tmp_path: Path) -> None:
    corrupt = tmp_path / "bad.zst"
    corrupt.write_bytes(b"definitely-not-zstd-frames")
    with pytest.raises(CompressionError):
        decompress_file(corrupt, tmp_path / "out.bin")


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"short payload",
        b"A" * 4096,  # Exact chunk boundary
        os.urandom(4096 * 3 + 17),  # Multi-chunk with partial tail
    ],
)
def test_crypto_encrypt_decrypt_roundtrip(tmp_path: Path, content: bytes) -> None:
    kp = generate_keypair()
    src = tmp_path / "plain.bin"
    enc = tmp_path / "plain.bin.enc"
    dec = tmp_path / "dec.bin"
    src.write_bytes(content)

    encrypt_file(src, enc, kp.public_key, chunk_size=4096)
    assert enc.read_bytes() != content
    decrypt_file(enc, dec, kp.private_key)
    assert dec.read_bytes() == content


def test_crypto_fails_on_wrong_key_and_tampering(tmp_path: Path) -> None:
    kp1 = generate_keypair()
    kp2 = generate_keypair()
    src = tmp_path / "secret.bin"
    enc = tmp_path / "secret.bin.enc"
    src.write_bytes(b"sensitive backup payload " * 300)
    encrypt_file(src, enc, kp1.public_key, chunk_size=1024)

    out_wrong = tmp_path / "wrong.bin"
    with pytest.raises(CryptoError):
        decrypt_file(enc, out_wrong, kp2.private_key)
    assert not out_wrong.exists()

    # Flip one byte in ciphertext body.
    tampered = tmp_path / "tampered.enc"
    raw = bytearray(enc.read_bytes())
    raw[-5] ^= 0xFF
    tampered.write_bytes(bytes(raw))
    with pytest.raises(CryptoError):
        decrypt_file(tampered, tmp_path / "t_out.bin", kp1.private_key)

    # Truncate before final chunk.
    truncated = tmp_path / "truncated.enc"
    truncated.write_bytes(enc.read_bytes()[:-40])
    with pytest.raises(CryptoError):
        decrypt_file(truncated, tmp_path / "tr_out.bin", kp1.private_key)

    # Append trailing byte after valid stream.
    extended = tmp_path / "extended.enc"
    extended.write_bytes(enc.read_bytes() + b"\x00")
    with pytest.raises(CryptoError):
        decrypt_file(extended, tmp_path / "ex_out.bin", kp1.private_key)


def test_private_key_file_permissions_and_roundtrip(tmp_path: Path) -> None:
    kp = generate_keypair()
    key_file = tmp_path / "backup.key"
    write_private_key_file(key_file, kp)
    if os.name != "nt":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert read_private_key_file(key_file) == kp.private_key

    with pytest.raises(FileExistsError):
        write_private_key_file(key_file, kp, force=False)


def test_snapshot_filename_parsing_and_retention_selection() -> None:
    ts = datetime(2026, 12, 9, 3, 0, 5)
    name = build_snapshot_filename(ts, archive_kind="tar", encrypted=True)
    assert name == "agenthub-20261209-030005.tar.zst.enc"

    parsed = parse_snapshot_filename(name)
    assert parsed is not None
    assert parsed.backup_date == date(2026, 12, 9)
    assert parsed.archive_kind == "tar"
    assert parsed.encrypted is True

    legacy_db = parse_snapshot_filename("agenthub-20261201-030000.db.zst.age")
    assert legacy_db is not None
    assert legacy_db.archive_kind == "db"
    assert legacy_db.encrypted is True

    assert parse_snapshot_filename("README.md") is None
    assert parse_snapshot_filename("agenthub-20269999-030000.tar.zst.enc") is None

    files = [
        DriveFile("f_old", "agenthub-20260909-030000.tar.zst.enc", 100, "a"),
        DriveFile("f_edge", "agenthub-20260910-030000.tar.zst.enc", 100, "b"),
        DriveFile("f_new1", "agenthub-20261209-030000.tar.zst.enc", 100, "c"),
        DriveFile("f_new2", "agenthub-20261209-140500.tar.zst.enc", 100, "d"),
        DriveFile("f_other", "notes.txt", 10, "e"),
    ]
    # 2026-12-09 minus 90 days = 2026-09-10 -> keep 09-10, expire 09-09.
    expired = select_expired_backups(
        files,
        retention_days=90,
        today=date(2026, 12, 9),
    )
    assert [f.file_id for f, _ in expired] == ["f_old"]

    latest = select_latest_for_date(files, date(2026, 12, 9))
    assert latest is not None
    assert latest[0].file_id == "f_new2"


def test_config_validation_raises_clear_errors(tmp_path: Path) -> None:
    sa_file = tmp_path / "sa.json"
    sa_file.write_text('{"type": "service_account"}', encoding="utf-8")
    kp = generate_keypair()

    # Missing folder ID when strict + enabled.
    with pytest.raises(BackupConfigError, match="AGENTHUB_BACKUP_DRIVE_FOLDER_ID"):
        BackupConfig.from_env(
            {
                "AGENTHUB_BACKUP_ENABLED": "true",
                "AGENTHUB_BACKUP_PUBLIC_KEY": kp.public_key,
                "AGENTHUB_BACKUP_SA_KEY_PATH": str(sa_file),
            },
            strict=True,
        )

    # Missing public key when encrypt=true.
    with pytest.raises(BackupConfigError, match="AGENTHUB_BACKUP_PUBLIC_KEY"):
        BackupConfig.from_env(
            {
                "AGENTHUB_BACKUP_ENABLED": "true",
                "AGENTHUB_BACKUP_DRIVE_FOLDER_ID": "folder123",
                "AGENTHUB_BACKUP_SA_KEY_PATH": str(sa_file),
            },
            strict=True,
        )

    # Missing SA credentials.
    with pytest.raises(BackupConfigError, match="Service Account"):
        BackupConfig.from_env(
            {
                "AGENTHUB_BACKUP_ENABLED": "true",
                "AGENTHUB_BACKUP_DRIVE_FOLDER_ID": "folder123",
                "AGENTHUB_BACKUP_ENCRYPT": "false",
            },
            strict=True,
        )

    # Invalid schedule time.
    with pytest.raises(BackupConfigError, match="AGENTHUB_BACKUP_SCHEDULE"):
        BackupConfig.from_env({"AGENTHUB_BACKUP_SCHEDULE": "25:99"})

    # Invalid retention days.
    with pytest.raises(BackupConfigError, match="AGENTHUB_BACKUP_RETENTION_DAYS"):
        BackupConfig.from_env({"AGENTHUB_BACKUP_RETENTION_DAYS": "0"})

    # Secret fields are masked in repr.
    cfg = BackupConfig.from_env(
        {
            "AGENTHUB_BACKUP_SA_KEY_JSON": '{"private_key": "TOP_SECRET_VALUE"}',
            "AGENTHUB_BACKUP_PRIVATE_KEY": kp.private_key,
        }
    )
    assert "TOP_SECRET_VALUE" not in repr(cfg)
    assert kp.private_key not in repr(cfg)


def test_scheduler_renders_units_and_calculates_next_run() -> None:
    svc = render_systemd_service(remote_base="/srv/hub", service_user="agenthub")
    assert "User=agenthub" in svc
    assert "--if-enabled" in svc

    timer = render_systemd_timer(schedule="03:15")
    assert "OnCalendar=*-*-* 03:15:00" in timer
    assert "Persistent=true" in timer

    cron = render_cron_entry(schedule="03:15", remote_base="/srv/hub")
    assert cron.startswith("15 3 * * * ")

    before = datetime(2026, 12, 9, 2, 30, 0, tzinfo=timezone.utc)
    assert seconds_until_next_run("03:00", now=before) == pytest.approx(1800.0)
    after = datetime(2026, 12, 9, 3, 30, 0, tzinfo=timezone.utc)
    assert seconds_until_next_run("03:00", now=after) == pytest.approx(23.5 * 3600)


def test_httplib2_proxy_info_is_enabled_with_pysocks() -> None:
    import httplib2

    proxy_info = httplib2.proxy_info_from_url("http://127.0.0.1:7890", "https")
    assert bool(proxy_info.isgood()) is True
    assert proxy_info.applies_to("www.googleapis.com") is True
