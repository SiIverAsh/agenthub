"""Tests for native automatic SSH tunnel configuration, on-demand startup, MCP retry, and daemon install."""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from agenthub.cli import main as cli_main
from agenthub.config import ClientConfig, load_client_config, save_client_config
from agenthub.mcp.server import MCPHandler
from agenthub.plugin_ops import (
    collect_plugin_doctor,
    install_all_plugins,
    uninstall_all_plugins,
)
from agenthub.server.app import create_app
from agenthub.ssh_tunnel import (
    _is_pid_alive,
    _read_tracked_pid,
    build_ssh_tunnel_command,
    ensure_ssh_tunnel,
    get_tunnel_pid_path,
    inspect_ssh_tunnel,
    parse_local_forward_endpoint,
    should_auto_tunnel,
    stop_ssh_tunnel,
)


def test_ssh_config_roundtrip_env_overrides_and_cli_init(tmp_path: Path, monkeypatch, capsys):
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("AGENTHUB_CONFIG", str(cfg_path))

    rc = cli_main.main(
        [
            "init",
            "--server",
            "http://127.0.0.1:8765",
            "--host-id",
            "MacBook",
            "--token",
            "aghub_tok",
            "--ssh",
            "user@lab-server.example.com",
            "--ssh-port",
            "2222",
            "--ssh-remote-port",
            "9876",
            "--ssh-identity",
            "~/.ssh/id_ed25519",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "user@lab-server.example.com (port 2222)" in out

    loaded = load_client_config(cfg_path)
    assert loaded.ssh_target == "user@lab-server.example.com"
    assert loaded.ssh_port == 2222
    assert loaded.ssh_remote_port == 9876
    assert loaded.ssh_identity_file == "~/.ssh/id_ed25519"
    assert loaded.ssh_auto_tunnel is True

    # Environment variable overrides
    monkeypatch.setenv("AGENTHUB_SSH_TARGET", "alias-host")
    monkeypatch.setenv("AGENTHUB_SSH_PORT", "")
    monkeypatch.setenv("AGENTHUB_SSH_AUTO_TUNNEL", "false")
    overridden = load_client_config(cfg_path)
    assert overridden.ssh_target == "alias-host"
    assert overridden.ssh_port is None
    assert overridden.ssh_auto_tunnel is False

    monkeypatch.delenv("AGENTHUB_SSH_TARGET")
    monkeypatch.delenv("AGENTHUB_SSH_PORT")
    monkeypatch.delenv("AGENTHUB_SSH_AUTO_TUNNEL")

    # --no-ssh clears SSH target cleanly
    rc_clear = cli_main.main(["init", "--no-ssh"])
    assert rc_clear == 0
    cleared = load_client_config(cfg_path)
    assert cleared.ssh_target == ""
    assert cleared.ssh_port is None


def test_build_ssh_tunnel_command_flags_and_validation():
    assert parse_local_forward_endpoint("http://127.0.0.1:8765") == ("127.0.0.1", 8765)
    assert parse_local_forward_endpoint("http://localhost:9000") == ("127.0.0.1", 9000)
    assert parse_local_forward_endpoint("http://[::1]:8765") == ("::1", 8765)
    assert parse_local_forward_endpoint("https://hub.example.com:8765") is None

    # Omits -p when ssh_port is None so ~/.ssh/config Port settings are respected
    cfg_alias = ClientConfig(
        server_url="http://127.0.0.1:8765",
        ssh_target="my-ssh-alias",
        ssh_port=None,
    )
    assert should_auto_tunnel(cfg_alias) is True
    cmd = build_ssh_tunnel_command(cfg_alias, ssh_bin="/usr/bin/ssh", connect_timeout=4)
    assert "-N" in cmd and "-T" in cmd
    assert "BatchMode=yes" in cmd
    assert "ExitOnForwardFailure=yes" in cmd
    assert "ConnectTimeout=4" in cmd
    assert "-p" not in cmd
    assert cmd[-2:] == ["-L", "127.0.0.1:8765:127.0.0.1:8765"] or cmd[-3:] == [
        "-L",
        "127.0.0.1:8765:127.0.0.1:8765",
        "my-ssh-alias",
    ]
    assert cmd[-1] == "my-ssh-alias"

    # IPv6 local forward wraps brackets properly
    cfg_v6 = ClientConfig(
        server_url="http://[::1]:8765",
        ssh_target="user@host",
        ssh_port=2200,
    )
    cmd_v6 = build_ssh_tunnel_command(cfg_v6, ssh_bin="/usr/bin/ssh")
    assert "-p" in cmd_v6 and "2200" in cmd_v6
    assert "[::1]:8765:127.0.0.1:8765" in cmd_v6

    # Rejects leading '-' option injection in ssh_target
    bad_cfg = ClientConfig(server_url="http://127.0.0.1:8765", ssh_target="-oProxyCommand=evil")
    with pytest.raises(ValueError, match="must not start with '-'"):
        build_ssh_tunnel_command(bad_cfg, ssh_bin="/usr/bin/ssh")


def _write_fake_ssh_process(tmp_path: Path, state_dir: Path) -> Path:
    """Create a cross-platform Python script mimicking `ssh -N -L local:remote` without raw sockets."""
    script = tmp_path / "fake_ssh.py"
    script.write_text(
        textwrap.dedent(
            f"""\
            import signal
            import sys
            import time
            from pathlib import Path

            args = sys.argv[1:]
            if "fail-auth@host" in args:
                sys.stderr.write("Permission denied (publickey).\\n")
                sys.stderr.flush()
                sys.exit(255)

            l_idx = args.index("-L")
            spec = args[l_idx + 1]
            _, local_port_s, _, _ = spec.rsplit(":", 3)
            flag = Path({str(state_dir)!r}) / f"port_{{local_port_s}}.open"
            flag.write_text("open", encoding="utf-8")

            running = True
            def _stop(*_a):
                global running
                running = False
                flag.unlink(missing_ok=True)
                sys.exit(0)

            signal.signal(signal.SIGTERM, _stop)
            signal.signal(signal.SIGINT, _stop)

            try:
                while running:
                    time.sleep(0.05)
            finally:
                flag.unlink(missing_ok=True)
            """
        ),
        encoding="utf-8",
    )
    if sys.platform != "win32":
        wrapper = tmp_path / "fake-ssh"
        wrapper.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        return wrapper
    return script


def test_on_demand_auto_tunnel_for_hubclient_mcp_and_cli_lifecycle(tmp_path: Path, monkeypatch, capsys):
    app = create_app(data_dir=tmp_path / "remote_hub", auth_token="aghub_test")
    app.state.store.seed_demo_paper_draft()
    tc = TestClient(app)

    state_dir = tmp_path / "ports"
    state_dir.mkdir()
    fake_ssh = _write_fake_ssh_process(tmp_path, state_dir)

    def _fake_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
        if not (state_dir / f"port_{port}.open").exists():
            return False
        # On Windows terminate() is TerminateProcess, so the fake ssh
        # never runs its flag-file cleanup; a stale flag alone does not
        # mean the port is still open. Require the tracked pid alive too.
        pid = _read_tracked_pid(get_tunnel_pid_path(tmp_path / "data"))
        return pid is not None and _is_pid_alive(pid)

    monkeypatch.setattr("agenthub.ssh_tunnel.shutil.which", lambda name: str(fake_ssh) if name == "ssh" else None)
    monkeypatch.setattr("agenthub.ssh_tunnel.is_local_port_open", _fake_port_open)

    local_port = 18765
    base_url = f"http://127.0.0.1:{local_port}"

    class _TunnelAwareHttpxClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def request(self, method, url, headers=None, params=None, content=None, **kwargs):
            if not _fake_port_open("127.0.0.1", local_port):
                raise httpx.ConnectError("All connection attempts failed")
            path = url.replace(base_url, "") or "/"
            return tc.request(method, path, headers=headers, params=params, content=content)

    monkeypatch.setattr("agenthub.cli.main.httpx.Client", _TunnelAwareHttpxClient)
    monkeypatch.setattr("agenthub.mcp.server.httpx.Client", _TunnelAwareHttpxClient)

    data_dir = tmp_path / "data"
    cfg_path = tmp_path / "config.toml"
    cfg = ClientConfig(
        server_url=base_url,
        token="aghub_test",
        host_id="MacBook",
        data_dir=data_dir,
        config_path=cfg_path,
        ssh_target="user@remote-hub",
        ssh_remote_host="127.0.0.1",
        ssh_remote_port=8765,
        ssh_auto_tunnel=True,
    )
    save_client_config(cfg)
    monkeypatch.setenv("AGENTHUB_CONFIG", str(cfg_path))

    try:
        assert _fake_port_open("127.0.0.1", local_port) is False

        # 1. HubClient automatically establishes the SSH tunnel on ConnectError and succeeds!
        client = cli_main.HubClient(cfg, local_db=False, timeout=4.0)
        projects = client.list_projects()
        assert len(projects) == 1
        assert projects[0]["name"] == "paper_draft"
        assert _fake_port_open("127.0.0.1", local_port) is True

        info = inspect_ssh_tunnel(cfg)
        assert info["local_port_open"] is True
        assert info["tracked_pid"] is not None

        # 2. `aghub tunnel down` tears down the background SSH process cleanly
        assert cli_main.main(["tunnel", "down", "--quiet"]) == 0
        assert _fake_port_open("127.0.0.1", local_port) is False

        # 3. MCPHandler hot-reloads ssh_target from config.toml and auto-opens the tunnel!
        stale_mcp_cfg = ClientConfig(
            server_url=base_url,
            token="aghub_test",
            host_id="MacBook",
            data_dir=data_dir,
            config_path=cfg_path,
            ssh_target="",  # initially unset before user ran `aghub init --ssh ...`
        )
        mcp = MCPHandler(stale_mcp_cfg, local_db=False)
        mcp_projects = mcp._api_get("/api/projects")
        assert len(mcp_projects) == 1
        assert mcp.cfg.ssh_target == "user@remote-hub"
        assert _fake_port_open("127.0.0.1", local_port) is True

        # 4. `aghub tunnel status --json` reports active tunnel
        capsys.readouterr()
        assert cli_main.main(["tunnel", "status", "--json"]) == 0
        st_json = json.loads(capsys.readouterr().out)
        assert st_json["configured"] is True
        assert st_json["local_port_open"] is True

        # 5. Failed SSH auth surfaces concise stderr diagnostic quickly without hanging
        stop_ssh_tunnel(cfg)
        bad_cfg = ClientConfig(
            server_url="http://127.0.0.1:18766",
            data_dir=tmp_path / "bad_data",
            ssh_target="fail-auth@host",
            ssh_remote_port=8765,
        )
        fail_res = ensure_ssh_tunnel(bad_cfg, connect_timeout=3.0)
        assert fail_res.ok is False
        assert "Permission denied (publickey)" in (fail_res.error or "")
    finally:
        stop_ssh_tunnel(cfg)


def test_plugin_install_all_includes_ssh_tunnel_when_configured(tmp_path: Path):
    home = tmp_path / "home"
    (home / ".gemini" / "config").mkdir(parents=True)
    cfg_path = home / ".config" / "agenthub" / "config.toml"
    cfg = ClientConfig(
        server_url="http://127.0.0.1:8765",
        host_id="MacBook",
        data_dir=home / ".local" / "share" / "agenthub",
        config_path=cfg_path,
        ssh_target="user@gpu-box",
    )
    save_client_config(cfg)

    res = install_all_plugins(home_dir=home, load_service=False)
    assert "ssh-tunnel" in res["installed"]
    assert Path(res["installed"]["ssh-tunnel"]["service_file"]).exists()

    report = collect_plugin_doctor(cfg, cli_main.HubClient, home_dir=home, local_db=True)
    assert report["ssh_tunnel"]["configured"] is True
    assert report["ssh_tunnel"]["target"] == "user@gpu-box"
    assert report["ssh_tunnel"]["daemon_installed"] is True
    assert report["integrations"]["ssh-tunnel"]["installed"] is True

    removed = uninstall_all_plugins(home_dir=home, unload_service=False)
    assert removed["ssh-tunnel"] is True
    assert not Path(res["installed"]["ssh-tunnel"]["service_file"]).exists()
