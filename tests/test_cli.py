"""Tests for CLI commands, config persistence, dirty-patch targeting, and backup archives."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tarfile
from pathlib import Path

from agenthub.adapters.base import ScannedSession
from agenthub.cli import main as cli_main
from agenthub.config import ClientConfig, load_client_config, save_client_config
from agenthub.models import TranscriptTurn
from agenthub.storage.sqlite_store import SQLiteStore


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def test_config_escape_newlines_and_0600_permissions(tmp_path: Path):
    cfg_path = tmp_path / "config.toml"
    cfg = ClientConfig(
        server_url="http://127.0.0.1:8765",
        token="aghub_line1\nline2",
        host_id='Mac"Book',
        data_dir=tmp_path / "data",
        config_path=cfg_path,
    )
    save_client_config(cfg)
    mode = stat.S_IMODE(cfg_path.stat().st_mode)
    if os.name == "nt":
        assert (mode & stat.S_IREAD) and (mode & stat.S_IWRITE)
    else:
        assert mode == 0o600
    loaded = load_client_config(cfg_path)
    assert loaded.token == "aghub_line1\nline2"
    assert loaded.host_id == 'Mac"Book'


def test_scan_and_redact_attaches_dirty_patch_only_to_latest_session(tmp_path: Path, monkeypatch):
    repo = tmp_path / "demo_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")

    class _FakeAdapter:
        name = "codex"

        def scan(self, project_filter=None, limit=None):
            return [
                ScannedSession(
                    agent="codex",
                    source_session_id="older",
                    title="Older session",
                    cwd=str(repo),
                    started_at="2026-11-25T10:00:00Z",
                    ended_at="2026-11-25T10:05:00Z",
                    turns=[TranscriptTurn(role="user", text="old")],
                ),
                ScannedSession(
                    agent="codex",
                    source_session_id="newer",
                    title="Newer session",
                    cwd=str(repo),
                    started_at="2026-11-26T10:00:00Z",
                    ended_at="2026-11-26T10:05:00Z",
                    turns=[TranscriptTurn(role="user", text="new")],
                ),
            ]

    monkeypatch.setitem(cli_main.ADAPTER_REGISTRY, "fake", _FakeAdapter)
    items, _ = cli_main._scan_and_redact(
        agents=["fake"],
        host_id="MacBook",
        project_path=None,
        limit=None,
        include_dirty=True,
    )
    by_sid = {it.source_session_id: it for it in items}
    assert by_sid["older"].dirty_patch is None
    assert by_sid["newer"].dirty_patch is not None
    assert "+x = 2" in by_sid["newer"].dirty_patch


def test_cli_search_edit_checkout_apply_patch_and_full_backup(tmp_path: Path, monkeypatch, capsys):
    data_dir = tmp_path / "hub_data"
    cfg_path = tmp_path / "cfg.toml"
    monkeypatch.setenv("AGENTHUB_CONFIG", str(cfg_path))
    monkeypatch.setenv("AGENTHUB_DATA_DIR", str(data_dir))

    # Build a local git repo with an uncommitted change
    repo = tmp_path / "myproj"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "notes.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "notes.txt")
    _git(repo, "commit", "-m", "init")
    (repo / "notes.txt").write_text("hello\nworld\n", encoding="utf-8")

    # Import a markdown session with dirty patch into local DB
    chat_md = tmp_path / "chat.md"
    chat_md.write_text("**User**: 排查内存泄漏\n**Assistant**: 已定位缓存未释放。\n", encoding="utf-8")
    rc = cli_main.main(
        [
            "import-file",
            str(chat_md),
            "--project",
            str(repo),
            "--agent",
            "deepseek",
            "--include-dirty",
            "--local-db",
        ]
    )
    assert rc == 0

    # `aghub search --project .` resolves cwd to project_id and supports Chinese query
    monkeypatch.chdir(repo)
    capsys.readouterr()
    rc = cli_main.main(["search", "内存泄漏", "--project", ".", "--local-db"])
    assert rc == 0
    assert "S1" in capsys.readouterr().out

    # `aghub edit` updates title & status
    rc = cli_main.main(["edit", "S1", "--title", "修复内存泄漏", "--status", "paused", "--local-db"])
    assert rc == 0
    detail = SQLiteStore(data_dir).get_node_detail("S1")
    assert detail.title == "修复内存泄漏"
    assert detail.status == "paused"
    assert detail.has_dirty_patch is True

    # `aghub backup *.tar.gz` creates full backup with DB + blobs
    bk_tar = tmp_path / "snap.tar.gz"
    rc = cli_main.main(["backup", str(bk_tar), "--data-dir", str(data_dir)])
    assert rc == 0
    with tarfile.open(bk_tar, "r:gz") as tf:
        names = tf.getnames()
        assert "agenthub.db" in names
        assert any(n.startswith("blobs/") for n in names)


def test_serve_init_token_does_not_override_env_token(tmp_path: Path, monkeypatch):
    captured: dict[str, object] = {}

    def _fake_uvicorn_run(app, **kwargs):
        captured["token"] = app.state.auth_token

    monkeypatch.setenv("AGENTHUB_TOKEN", "aghub_from_env_1234567890")
    monkeypatch.setattr(cli_main.uvicorn, "run", _fake_uvicorn_run)
    rc = cli_main.main(["serve", "--data-dir", str(tmp_path / "srv"), "--init-token"])
    assert rc == 0
    assert captured["token"] == "aghub_from_env_1234567890"


def test_cli_delete_node_and_delete_project(tmp_path: Path, monkeypatch, capsys):
    data_dir = tmp_path / "cli_del_data"
    cfg_path = tmp_path / "cli_del_cfg.toml"
    monkeypatch.setenv("AGENTHUB_CONFIG", str(cfg_path))
    monkeypatch.setenv("AGENTHUB_DATA_DIR", str(data_dir))

    store = SQLiteStore(data_dir)
    store.seed_demo_paper_draft()
    assert store.stats()["nodes"] == 5

    # delete-node removes S3
    rc = cli_main.main(["delete-node", "S3", "--local-db"])
    assert rc == 0
    assert "Deleted node [S3]" in capsys.readouterr().out
    assert store.stats()["nodes"] == 4

    # delete-project without --yes fails cleanly
    rc_no = cli_main.main(["delete-project", "paper_draft", "--local-db"])
    assert rc_no == 1
    assert "--yes" in capsys.readouterr().err
    assert store.stats()["projects"] == 1

    # delete-project with --yes purges project and all remaining nodes
    rc_yes = cli_main.main(["delete-project", "paper_draft", "--yes", "--local-db"])
    assert rc_yes == 0
    assert "deleted_nodes=4" in capsys.readouterr().out
    assert store.stats() == {"projects": 0, "hosts": 3, "nodes": 0}
