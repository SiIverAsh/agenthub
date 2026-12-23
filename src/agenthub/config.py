"""Configuration helpers for AgentHub CLI, server, and MCP."""

from __future__ import annotations

import os
import platform
import secrets
import socket
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "agenthub" / "config.toml"
DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "agenthub"
DEFAULT_SERVER_URL = "http://127.0.0.1:8765"
DEFAULT_SSH_REMOTE_HOST = "127.0.0.1"
DEFAULT_SSH_REMOTE_PORT = 8765


def _parse_bool(val: object, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in ("1", "true", "yes", "on"):
            return True
        if norm in ("0", "false", "no", "off"):
            return False
    return default


def _parse_optional_port(val: object) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    raw = str(val).strip()
    if not raw:
        return None
    port = int(raw)
    if port <= 0:
        return None
    if port > 65535:
        raise ValueError(f"Invalid TCP port: {port}")
    return port


def default_host_id() -> str:
    """Return a clean, readable default host identifier."""
    raw = socket.gethostname().strip()
    if raw.endswith(".local"):
        raw = raw[:-6]
    return raw or "unknown-host"


def default_os_label() -> str:
    """Return a short OS label."""
    sys_name = platform.system()
    if sys_name == "Darwin":
        return f"macOS {platform.mac_ver()[0]}".strip()
    if sys_name == "Linux":
        return "Linux"
    if sys_name == "Windows":
        return "Windows"
    return sys_name or "Unknown"


@dataclass
class ClientConfig:
    server_url: str = DEFAULT_SERVER_URL
    token: str = ""
    host_id: str = ""
    data_dir: Path = DEFAULT_DATA_DIR
    config_path: Path = DEFAULT_CONFIG_PATH
    exclude_paths: list[str] = field(default_factory=list)
    ssh_target: str = ""
    ssh_port: int | None = None
    ssh_remote_host: str = DEFAULT_SSH_REMOTE_HOST
    ssh_remote_port: int = DEFAULT_SSH_REMOTE_PORT
    ssh_identity_file: str = ""
    ssh_auto_tunnel: bool = True

    def __post_init__(self) -> None:
        if not self.host_id:
            self.host_id = default_host_id()


def is_path_excluded(path: Path | str | None, exclude_paths: list[str]) -> bool:
    """Return True if path falls under any configured exclude_paths prefix."""
    if not path or not exclude_paths:
        return False
    try:
        raw_target = Path(path).expanduser()
        target = raw_target.resolve() if raw_target.exists() else raw_target
    except OSError:
        return False

    for raw_pat in exclude_paths:
        pat_str = raw_pat.strip()
        if not pat_str:
            continue
        try:
            raw_p = Path(pat_str).expanduser()
            pat = raw_p.resolve() if raw_p.exists() else raw_p
        except OSError:
            continue
        if target == pat or pat in target.parents:
            return True
    return False


def load_client_config(config_path: Path | None = None) -> ClientConfig:
    """Load configuration from TOML file with environment variable overrides."""
    path = config_path or Path(os.environ.get("AGENTHUB_CONFIG", str(DEFAULT_CONFIG_PATH))).expanduser()
    cfg = ClientConfig(config_path=path)

    if path.exists():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[warn] Failed to parse config file {path}: {exc}", file=sys.stderr)
            data = {}
        client_sec = data.get("client", data)
        if isinstance(client_sec, dict):
            if client_sec.get("server_url"):
                cfg.server_url = str(client_sec["server_url"]).rstrip("/")
            if client_sec.get("token"):
                cfg.token = str(client_sec["token"])
            if client_sec.get("host_id"):
                cfg.host_id = str(client_sec["host_id"])
            if client_sec.get("data_dir"):
                cfg.data_dir = Path(str(client_sec["data_dir"])).expanduser()
            raw_excludes = client_sec.get("exclude_paths")
            if isinstance(raw_excludes, list):
                cfg.exclude_paths = [str(p).strip() for p in raw_excludes if str(p).strip()]
            if "ssh_target" in client_sec:
                cfg.ssh_target = str(client_sec["ssh_target"]).strip()
            if "ssh_port" in client_sec:
                cfg.ssh_port = _parse_optional_port(client_sec["ssh_port"])
            if client_sec.get("ssh_remote_host"):
                cfg.ssh_remote_host = str(client_sec["ssh_remote_host"]).strip()
            if client_sec.get("ssh_remote_port"):
                cfg.ssh_remote_port = _parse_optional_port(client_sec["ssh_remote_port"]) or DEFAULT_SSH_REMOTE_PORT
            if "ssh_identity_file" in client_sec:
                cfg.ssh_identity_file = str(client_sec["ssh_identity_file"]).strip()
            if "ssh_auto_tunnel" in client_sec:
                cfg.ssh_auto_tunnel = _parse_bool(client_sec["ssh_auto_tunnel"], default=True)

        ssh_sec = data.get("ssh")
        if isinstance(ssh_sec, dict):
            if "target" in ssh_sec:
                cfg.ssh_target = str(ssh_sec["target"]).strip()
            if "port" in ssh_sec:
                cfg.ssh_port = _parse_optional_port(ssh_sec["port"])
            if ssh_sec.get("remote_host"):
                cfg.ssh_remote_host = str(ssh_sec["remote_host"]).strip()
            if ssh_sec.get("remote_port"):
                cfg.ssh_remote_port = _parse_optional_port(ssh_sec["remote_port"]) or DEFAULT_SSH_REMOTE_PORT
            if "identity_file" in ssh_sec:
                cfg.ssh_identity_file = str(ssh_sec["identity_file"]).strip()
            if "auto_tunnel" in ssh_sec:
                cfg.ssh_auto_tunnel = _parse_bool(ssh_sec["auto_tunnel"], default=True)

    if env_url := os.environ.get("AGENTHUB_SERVER"):
        cfg.server_url = env_url.rstrip("/")
    if env_token := os.environ.get("AGENTHUB_TOKEN"):
        cfg.token = env_token
    if env_host := os.environ.get("AGENTHUB_HOST_ID"):
        cfg.host_id = env_host
    if env_data := os.environ.get("AGENTHUB_DATA_DIR"):
        cfg.data_dir = Path(env_data).expanduser()
    if env_excludes := os.environ.get("AGENTHUB_EXCLUDE_PATHS"):
        cfg.exclude_paths = [p.strip() for p in env_excludes.split(",") if p.strip()]
    if (env_ssh_target := os.environ.get("AGENTHUB_SSH_TARGET")) is not None:
        cfg.ssh_target = env_ssh_target.strip()
    if (env_ssh_port := os.environ.get("AGENTHUB_SSH_PORT")) is not None:
        cfg.ssh_port = _parse_optional_port(env_ssh_port)
    if env_ssh_rhost := os.environ.get("AGENTHUB_SSH_REMOTE_HOST"):
        cfg.ssh_remote_host = env_ssh_rhost.strip()
    if env_ssh_rport := os.environ.get("AGENTHUB_SSH_REMOTE_PORT"):
        cfg.ssh_remote_port = _parse_optional_port(env_ssh_rport) or DEFAULT_SSH_REMOTE_PORT
    if (env_ssh_key := os.environ.get("AGENTHUB_SSH_IDENTITY_FILE")) is not None:
        cfg.ssh_identity_file = env_ssh_key.strip()
    if (env_ssh_auto := os.environ.get("AGENTHUB_SSH_AUTO_TUNNEL")) is not None:
        cfg.ssh_auto_tunnel = _parse_bool(env_ssh_auto, default=True)

    return cfg


def save_client_config(cfg: ClientConfig) -> Path:
    """Write client configuration to TOML atomically with restrictive 0600 permissions."""
    path = cfg.config_path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)

    def _escape(val: str) -> str:
        return (
            val.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\r", "\\r")
            .replace("\n", "\\n")
            .replace("\t", "\\t")
        )

    lines = [
        "[client]",
        f'server_url = "{_escape(cfg.server_url.rstrip("/"))}"',
        f'token = "{_escape(cfg.token)}"',
        f'host_id = "{_escape(cfg.host_id)}"',
        f'data_dir = "{_escape(str(cfg.data_dir))}"',
    ]
    if cfg.exclude_paths:
        items_str = ", ".join(f'"{_escape(p)}"' for p in cfg.exclude_paths if p.strip())
        lines.append(f"exclude_paths = [{items_str}]")

    has_ssh_section = bool(
        cfg.ssh_target
        or cfg.ssh_port is not None
        or cfg.ssh_identity_file
        or cfg.ssh_remote_host != DEFAULT_SSH_REMOTE_HOST
        or cfg.ssh_remote_port != DEFAULT_SSH_REMOTE_PORT
        or not cfg.ssh_auto_tunnel
    )
    if has_ssh_section:
        lines.extend(
            [
                "",
                "[ssh]",
                f'target = "{_escape(cfg.ssh_target.strip())}"',
            ]
        )
        if cfg.ssh_port is not None:
            lines.append(f"port = {int(cfg.ssh_port)}")
        lines.append(f'remote_host = "{_escape(cfg.ssh_remote_host.strip() or DEFAULT_SSH_REMOTE_HOST)}"')
        lines.append(f"remote_port = {int(cfg.ssh_remote_port)}")
        if cfg.ssh_identity_file.strip():
            lines.append(f'identity_file = "{_escape(cfg.ssh_identity_file.strip())}"')
        lines.append(f"auto_tunnel = {'true' if cfg.ssh_auto_tunnel else 'false'}")
    content = "\n".join(lines) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def generate_token() -> str:
    """Generate a high-entropy bearer token."""
    return f"aghub_{secrets.token_urlsafe(32)}"
