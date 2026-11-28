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
