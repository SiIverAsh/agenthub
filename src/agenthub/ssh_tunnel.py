"""Non-interactive OpenSSH local port-forwarding tunnel manager for AgentHub."""

from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from agenthub.config import ClientConfig

_ACTIVE_PROCS: dict[int, subprocess.Popen[Any]] = {}
_MAX_LOG_BYTES = 256 * 1024
_SAFE_HOST_RE = re.compile(r"^[^\s\x00-\x1f]+$")


@dataclass
class TunnelStatus:
    ok: bool
    active: bool
    started: bool = False
    target: str = ""
    local_host: str = ""
    local_port: int = 0
    remote_host: str = ""
    remote_port: int = 0
    pid: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "active": self.active,
            "started": self.started,
            "target": self.target,
            "local_host": self.local_host,
            "local_port": self.local_port,
            "remote_host": self.remote_host,
            "remote_port": self.remote_port,
            "pid": self.pid,
            "error": self.error,
        }


def get_tunnel_pid_path(data_dir: Path) -> Path:
    return Path(data_dir).expanduser() / "ssh-tunnel.pid"


def get_tunnel_log_path(data_dir: Path) -> Path:
    return Path(data_dir).expanduser() / "ssh-tunnel.log"


def parse_local_forward_endpoint(server_url: str) -> tuple[str, int] | None:
    """Extract (bind_host, port) if server_url points to a local loopback address."""
    parsed = urlparse(server_url.strip())
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return None
    bind_host = "::1" if host == "::1" else "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port <= 0 or port > 65535:
        return None
    return bind_host, port


def should_auto_tunnel(cfg: ClientConfig) -> bool:
    """Return True when automatic on-demand SSH tunneling is configured and applicable."""
    return bool(
        cfg.ssh_target.strip()
        and cfg.ssh_auto_tunnel
        and parse_local_forward_endpoint(cfg.server_url) is not None
    )


def is_local_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    """Return True if a TCP listener is accepting connections on (host, port)."""
    if port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _validate_ssh_token(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} is empty")
    if cleaned.startswith("-"):
        raise ValueError(f"{field_name} must not start with '-': {cleaned!r}")
    if not _SAFE_HOST_RE.match(cleaned):
        raise ValueError(f"{field_name} contains whitespace or control characters: {cleaned!r}")
    return cleaned


def _format_forward_host(host: str) -> str:
    if ":" in host and not (host.startswith("[") and host.endswith("]")):
        return f"[{host}]"
    return host


def build_ssh_tunnel_command(
    cfg: ClientConfig,
    *,
    ssh_bin: str | None = None,
    connect_timeout: int = 5,
) -> list[str]:
    """Build a safe, non-interactive `ssh -N -L ...` port-forwarding command."""
    target = _validate_ssh_token(cfg.ssh_target, "ssh_target")
    remote_host = _validate_ssh_token(cfg.ssh_remote_host or "127.0.0.1", "ssh_remote_host")
    remote_port = int(cfg.ssh_remote_port)
    if remote_port <= 0 or remote_port > 65535:
        raise ValueError(f"Invalid ssh_remote_port: {remote_port}")

    endpoint = parse_local_forward_endpoint(cfg.server_url)
    if endpoint is None:
        raise ValueError(
            f"SSH tunnel requires a loopback server_url (e.g. http://127.0.0.1:8765), got {cfg.server_url!r}"
        )
    local_host, local_port = endpoint

    exe = ssh_bin or shutil.which("ssh")
    if not exe:
        raise FileNotFoundError("OpenSSH client (`ssh`) not found in PATH")

    # A .py ssh wrapper cannot be exec'd directly on Windows
    # (WinError 193: not a valid Win32 application); run it with
    # the current interpreter instead.
    exe_cmd = [sys.executable, exe] if exe.lower().endswith(".py") else [exe]

    forward_spec = (
        f"{_format_forward_host(local_host)}:{local_port}:"
        f"{_format_forward_host(remote_host)}:{remote_port}"
    )

    cmd: list[str] = [
        *exe_cmd,
        "-N",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        f"ConnectTimeout={max(1, int(connect_timeout))}",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
    ]
    if cfg.ssh_port is not None and int(cfg.ssh_port) > 0:
        port_num = int(cfg.ssh_port)
        if port_num > 65535:
            raise ValueError(f"Invalid ssh_port: {port_num}")
        cmd.extend(["-p", str(port_num)])
    if cfg.ssh_identity_file.strip():
        key_path = str(Path(cfg.ssh_identity_file.strip()).expanduser())
        cmd.extend(["-i", key_path])

    cmd.extend(["-L", forward_spec, target])
    return cmd


def _reap_local_children() -> None:
    for pid, proc in list(_ACTIVE_PROCS.items()):
        if proc.poll() is not None:
            _ACTIVE_PROCS.pop(pid, None)


def _is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    _reap_local_children()
    proc = _ACTIVE_PROCS.get(pid)
    if proc is not None:
        return proc.poll() is None
    if os.name == "nt":
        try:
            res = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                text=True,
                check=False,
            )
            return str(pid) in (res.stdout or "")
        except OSError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_tracked_pid(pid_path: Path) -> int | None:
    if not pid_path.exists():
        return None
    try:
        raw = pid_path.read_text(encoding="utf-8").strip()
        pid = int(raw)
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


def _write_tracked_pid(pid_path: Path, pid: int) -> None:
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(f"{pid}\n", encoding="utf-8")
    try:
        os.chmod(pid_path, 0o600)
    except OSError:
        pass


def _read_log_tail(log_path: Path, max_lines: int = 4) -> str:
    if not log_path.exists():
        return ""
    try:
        lines = [
            ln.strip()
            for ln in log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip()
        ]
        return " | ".join(lines[-max_lines:])
    except OSError:
        return ""


def _open_log_file(log_path: Path):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if log_path.exists() and log_path.stat().st_size > _MAX_LOG_BYTES:
            tail = log_path.read_bytes()[-65536:]
            log_path.write_bytes(tail)
    except OSError:
        pass
    fh = open(log_path, "ab")
    try:
        os.chmod(log_path, 0o600)
    except OSError:
        pass
    return fh


def ensure_ssh_tunnel(
    cfg: ClientConfig,
    *,
    connect_timeout: float = 5.0,
    spawn_fn: Any = None,
    ssh_bin: str | None = None,
) -> TunnelStatus:
    """Ensure the configured local SSH port-forwarding tunnel is listening."""
    target = cfg.ssh_target.strip()
    endpoint = parse_local_forward_endpoint(cfg.server_url)
    if not target:
        return TunnelStatus(ok=False, active=False, error="ssh_target is not configured")
    if endpoint is None:
        return TunnelStatus(
            ok=False,
            active=False,
            target=target,
            error=f"server_url {cfg.server_url!r} is not a local loopback address",
        )

    local_host, local_port = endpoint
    remote_host = cfg.ssh_remote_host.strip() or "127.0.0.1"
    remote_port = int(cfg.ssh_remote_port)
    pid_path = get_tunnel_pid_path(cfg.data_dir)
    log_path = get_tunnel_log_path(cfg.data_dir)

    tracked_pid = _read_tracked_pid(pid_path)
    alive_pid = tracked_pid if _is_pid_alive(tracked_pid) else None
    if tracked_pid and not alive_pid:
        pid_path.unlink(missing_ok=True)

    # Fast path: port is already accepting connections (tunnel or persistent daemon is up)
    if is_local_port_open(local_host, local_port):
        return TunnelStatus(
            ok=True,
            active=True,
            started=False,
            target=target,
            local_host=local_host,
            local_port=local_port,
            remote_host=remote_host,
            remote_port=remote_port,
            pid=alive_pid,
        )

    eff_timeout = max(0.3, float(connect_timeout))

    # If an AgentHub-spawned ssh process is already in the middle of handshaking, wait briefly
    if alive_pid is not None:
        wait_deadline = time.monotonic() + min(eff_timeout, 2.5)
        while time.monotonic() < wait_deadline:
            if is_local_port_open(local_host, local_port, timeout=0.15):
                return TunnelStatus(
                    ok=True,
                    active=True,
                    started=False,
                    target=target,
                    local_host=local_host,
                    local_port=local_port,
                    remote_host=remote_host,
                    remote_port=remote_port,
                    pid=alive_pid,
                )
            if not _is_pid_alive(alive_pid):
                pid_path.unlink(missing_ok=True)
                break
            time.sleep(0.05)

    try:
        ssh_connect_sec = max(1, min(10, int(eff_timeout) + 2))
        cmd = build_ssh_tunnel_command(cfg, ssh_bin=ssh_bin, connect_timeout=ssh_connect_sec)
    except Exception as exc:
        return TunnelStatus(
            ok=False,
            active=False,
            target=target,
            local_host=local_host,
            local_port=local_port,
            remote_host=remote_host,
            remote_port=remote_port,
            error=str(exc),
        )

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
    }
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "CREATE_NO_WINDOW", 0
        )
        if flags:
            popen_kwargs["creationflags"] = flags
    else:
        popen_kwargs["start_new_session"] = True

    spawner = spawn_fn or subprocess.Popen
    log_fh = _open_log_file(log_path)
    try:
        log_size_before = log_path.stat().st_size if log_path.exists() else 0
    except OSError:
        log_size_before = 0

    try:
        proc = spawner(cmd, stderr=log_fh, **popen_kwargs)
    except Exception as exc:
        return TunnelStatus(
            ok=False,
            active=False,
            target=target,
            local_host=local_host,
            local_port=local_port,
            remote_host=remote_host,
            remote_port=remote_port,
            error=f"Failed to spawn ssh: {exc}",
        )
    finally:
        try:
            log_fh.close()
        except OSError:
            pass

    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        _write_tracked_pid(pid_path, pid)
        if isinstance(proc, subprocess.Popen):
            _ACTIVE_PROCS[pid] = proc

    deadline = time.monotonic() + eff_timeout
    while time.monotonic() < deadline:
        if is_local_port_open(local_host, local_port, timeout=0.15):
            return TunnelStatus(
                ok=True,
                active=True,
                started=True,
                target=target,
                local_host=local_host,
                local_port=local_port,
                remote_host=remote_host,
                remote_port=remote_port,
                pid=pid,
            )
        rc = proc.poll() if hasattr(proc, "poll") else None
        if rc is not None:
            pid_path.unlink(missing_ok=True)
            if isinstance(pid, int):
                _ACTIVE_PROCS.pop(pid, None)
            err_tail = ""
            try:
                if log_path.exists():
                    with open(log_path, "rb") as rfh:
                        rfh.seek(log_size_before)
                        chunk = rfh.read().decode("utf-8", errors="replace").strip()
                    err_tail = " | ".join(ln.strip() for ln in chunk.splitlines() if ln.strip())
            except OSError:
                err_tail = _read_log_tail(log_path)
            detail = f"ssh exited with code {rc}" + (f": {err_tail}" if err_tail else "")
            return TunnelStatus(
                ok=False,
                active=False,
                started=False,
                target=target,
                local_host=local_host,
                local_port=local_port,
                remote_host=remote_host,
                remote_port=remote_port,
                error=detail,
            )
        time.sleep(0.05)

    return TunnelStatus(
        ok=False,
        active=is_local_port_open(local_host, local_port, timeout=0.1),
        started=False,
        target=target,
        local_host=local_host,
        local_port=local_port,
        remote_host=remote_host,
        remote_port=remote_port,
        pid=pid,
        error=f"SSH tunnel handshake timed out after {eff_timeout:.1f}s",
    )


def stop_ssh_tunnel(cfg: ClientConfig, *, timeout: float = 3.0) -> bool:
    """Terminate the tracked background SSH tunnel process, if running."""
    pid_path = get_tunnel_pid_path(cfg.data_dir)
    pid = _read_tracked_pid(pid_path)
    if not pid or not _is_pid_alive(pid):
        pid_path.unlink(missing_ok=True)
        return False

    proc = _ACTIVE_PROCS.pop(pid, None)
    try:
        if proc is not None:
            proc.terminate()
        elif os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        pid_path.unlink(missing_ok=True)
        return False

    deadline = time.monotonic() + max(0.2, timeout)
    while time.monotonic() < deadline:
        if proc is not None:
            if proc.poll() is not None:
                break
        elif not _is_pid_alive(pid):
            break
        time.sleep(0.05)
    else:
        try:
            if proc is not None:
                proc.kill()
            elif os.name != "nt":
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    pid_path.unlink(missing_ok=True)
    return True


def inspect_ssh_tunnel(cfg: ClientConfig) -> dict[str, Any]:
    """Inspect SSH tunnel configuration and live port/process status without spawning."""
    target = cfg.ssh_target.strip()
    endpoint = parse_local_forward_endpoint(cfg.server_url)
    local_host, local_port = endpoint if endpoint else ("", 0)
    remote_host = cfg.ssh_remote_host.strip() or "127.0.0.1"
    remote_port = int(cfg.ssh_remote_port)

    pid_path = get_tunnel_pid_path(cfg.data_dir)
    log_path = get_tunnel_log_path(cfg.data_dir)
    tracked_pid = _read_tracked_pid(pid_path)
    alive_pid = tracked_pid if _is_pid_alive(tracked_pid) else None
    if tracked_pid and not alive_pid:
        pid_path.unlink(missing_ok=True)

    port_open = is_local_port_open(local_host, local_port) if endpoint else False
    last_log = "" if port_open else _read_log_tail(log_path, max_lines=2)

    return {
        "configured": bool(target),
        "auto_tunnel": bool(cfg.ssh_auto_tunnel),
        "target": target,
        "ssh_port": cfg.ssh_port,
        "identity_file": cfg.ssh_identity_file or None,
        "local_endpoint": f"{local_host}:{local_port}" if endpoint else None,
        "remote_endpoint": f"{remote_host}:{remote_port}" if target else None,
        "local_port_open": port_open,
        "tracked_pid": alive_pid,
        "log_path": str(log_path),
        "last_log": last_log or None,
    }


def run_ssh_tunnel_foreground(cfg: ClientConfig, *, connect_timeout: int = 10) -> int:
    """Run `ssh -N -L ...` in the foreground (entrypoint for launchd / systemd --user)."""
    if not cfg.ssh_target.strip() or parse_local_forward_endpoint(cfg.server_url) is None:
        return 0

    # Hand off cleanly if an on-demand AgentHub background tunnel is currently holding the port
    stop_ssh_tunnel(cfg)

    endpoint = parse_local_forward_endpoint(cfg.server_url)
    if endpoint and is_local_port_open(endpoint[0], endpoint[1]):
        # Another process (e.g., local `aghub serve` or manual ssh) already owns the port
        return 0

    cmd = build_ssh_tunnel_command(cfg, connect_timeout=connect_timeout)
    if os.name != "nt":
        os.execvp(cmd[0], cmd)
    proc = subprocess.run(cmd, check=False)
    return int(proc.returncode)
