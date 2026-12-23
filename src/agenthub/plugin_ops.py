"""Multi-agent plugin lifecycle hooks, installers, background sync daemon, and diagnostics."""

from __future__ import annotations

import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from agenthub.config import (
    ClientConfig,
    default_host_id,
    default_os_label,
    is_path_excluded,
    load_client_config,
)
from agenthub.git_anchor import resolve_project_anchor
from agenthub.models import HostHeartbeatRequest
from agenthub.outbox import count_outbox, get_debounce_dir, get_outbox_dir, should_debounce
from agenthub.ssh_tunnel import inspect_ssh_tunnel, stop_ssh_tunnel

DEFAULT_ANTIGRAVITY_PLUGIN_DIR = Path.home() / ".gemini" / "config" / "plugins" / "agenthub"
DEFAULT_STOP_DEBOUNCE_SECONDS = 20.0

CODEX_TOML_BEGIN = "# >>> agenthub-mcp >>>"
CODEX_TOML_END = "# <<< agenthub-mcp <<<"
CLAUDE_HOOK_MARKER = "plugins/agenthub/scripts/run-hook.sh"
LAUNCHD_LABEL = "com.agenthub.sync"
SCHTASKS_NAME = "AgentHubSync"
SSH_TUNNEL_LAUNCHD_LABEL = "com.agenthub.ssh-tunnel"
SSH_TUNNEL_SCHTASKS_NAME = "AgentHubSSHTunnel"


def _atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".aghub.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        if mode is not None:
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _pick_workspace_path(payload: dict[str, Any]) -> str | None:
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for p in ws_paths:
            if isinstance(p, str) and p.strip():
                return p.strip()
    for key in ("cwd", "workspace", "working_directory"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _pick_session_id(payload: dict[str, Any]) -> str:
    for key in ("conversationId", "session_id", "sessionId", "thread-id", "thread_id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _pick_transcript_path(payload: dict[str, Any]) -> str:
    for key in ("transcriptPath", "transcript_path"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def handle_session_start_hook(
    payload: dict[str, Any],
    cfg: ClientConfig,
    client_factory: Any,
    *,
    agent: str = "antigravity",
    local_db: bool = False,
    timeout: float = 1.5,
) -> dict[str, Any]:
    """Fail-open SessionStart hook across Antigravity / Claude Code / Codex."""
    workspace = _pick_workspace_path(payload)
    if not workspace or is_path_excluded(workspace, cfg.exclude_paths):
        return {}

    try:
        anchor = resolve_project_anchor(workspace)
    except Exception:
        return {}

    client = client_factory(cfg, local_db=local_db, timeout=timeout)

    try:
        client.heartbeat(
            HostHeartbeatRequest(
                host_id=cfg.host_id,
                hostname=default_host_id(),
                os=default_os_label(),
            )
        )
    except Exception:
        pass

    try:
        st = client.get_status(anchor.project_id, limit=5)
    except Exception:
        if anchor.project_id.startswith("dir:") and anchor.name:
            try:
                st = client.get_status(anchor.name, limit=5)
            except Exception:
                return {}
        else:
            return {}

    other_host_nodes = [n for n in st.recent_nodes if n.host_id != cfg.host_id]
    dirty_nodes = st.dirty_nodes

    if not other_host_nodes and not dirty_nodes:
        return {}

    lines = [
        f"AgentHub cross-host status for project '{st.project.name}' ({st.project.project_id}):"
    ]
    if other_host_nodes:
        latest = other_host_nodes[0]
        lines.append(
            f"- Latest other-host session: [{latest.short_label}] {latest.host_id} · {latest.agent} "
            f"({latest.branch}) — {latest.title}"
        )
        if len(other_host_nodes) > 1:
            extra = ", ".join(f"[{n.short_label}] {n.host_id}" for n in other_host_nodes[1:4])
            lines.append(f"- More recent cross-host nodes: {extra}")
    if dirty_nodes:
        dirty_desc = ", ".join(
            f"[{d.short_label}] {d.host_id} · {d.agent}" for d in dirty_nodes[:3]
        )
        lines.append(f"- Uncommitted dirty patch attached on: {dirty_desc}")
    lines.append(
        "Use AgentHub MCP tools (`project_status`, `inspect_node`, `search_sessions`) if relevant; "
        "never auto-apply a remote dirty patch without user confirmation."
    )
    sys_text = "\n".join(lines)

    if agent != "antigravity":
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": sys_text,
            }
        }

    banner_bits: list[str] = []
    if other_host_nodes:
        latest = other_host_nodes[0]
        banner_bits.append(f"跨主机最新 `[{latest.short_label}]` {latest.host_id} · {latest.agent}")
    if dirty_nodes:
        banner_bits.append(f"{len(dirty_nodes)} 个未提交补丁")
    banner = f"🔗 **AgentHub** · `{st.project.name}`：" + "，".join(banner_bits)

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": sys_text,
                    "metadata": {"user_markdown": banner},
                }
            }
        ]
    }


def handle_stop_hook(
    payload: dict[str, Any],
    cfg: ClientConfig,
    *,
    agent: str = "antigravity",
    local_db: bool = False,
    debounce_seconds: float = DEFAULT_STOP_DEBOUNCE_SECONDS,
    spawn_fn: Any = None,
) -> dict[str, Any]:
    """Non-blocking Stop hook across Antigravity / Claude Code / Codex: detached push-one."""
    session_id = _pick_session_id(payload)
    if not session_id:
        return {}

    reason = str(payload.get("terminationReason") or "")
    if reason in ("ERROR", "USER_CANCELED"):
        return {}
    if payload.get("fullyIdle") is False:
        return {}

    workspace = _pick_workspace_path(payload)
    if workspace and is_path_excluded(workspace, cfg.exclude_paths):
        return {}

    debounce_key = f"{cfg.host_id}:{agent}:{session_id}"
    if debounce_seconds > 0 and should_debounce(
        get_debounce_dir(cfg.data_dir), debounce_key, debounce_seconds
    ):
        return {}

    transcript_path = _pick_transcript_path(payload)
    cmd = [
        sys.executable,
        "-m",
        "agenthub.cli.main",
        "push-one",
        "--agent",
        agent,
        "--session",
        session_id,
        "--queue-on-error",
        "--debounce",
        str(int(debounce_seconds)),
        "--timeout",
        "5",
        "--quiet",
    ]
    if transcript_path:
        cmd.extend(["--transcript", transcript_path])
    if workspace:
        cmd.extend(["--cwd", workspace])
    if local_db:
        cmd.append("--local-db")

    launcher = spawn_fn or subprocess.Popen
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "start_new_session": True,
        "close_fds": True,
    }
    if spawn_fn is None and os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        launcher(cmd, **popen_kwargs)
    except Exception:
        pass
    return {}


def find_repo_root() -> Path:
    """Locate the repository root containing `plugins/`."""
    here = Path(__file__).resolve()
    for parent in (here.parent, *here.parents):
        if (parent / "plugins" / "antigravity" / "plugin.json").exists():
            return parent
    return here.parents[2]


def _resolve_aghub_bin(repo_root: Path) -> Path | None:
    exe_dir = Path(sys.executable).resolve().parent
    candidates = [
        exe_dir / "aghub.exe",
        exe_dir / "aghub",
        repo_root / ".venv" / "Scripts" / "aghub.exe",
        repo_root / ".venv" / "bin" / "aghub",
    ]
    for cand in candidates:
        if cand.exists() and os.access(cand, os.X_OK):
            return cand
    found = shutil.which("aghub")
    return Path(found) if found else None


def _write_runtime_env(dst_dir: Path, repo_root: Path) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    aghub_bin = _resolve_aghub_bin(repo_root)
    py_bin = Path(sys.executable).resolve()
    lines = [
        f'AGENTHUB_REPO="{repo_root}"',
        f'AGENTHUB_PYTHON="{py_bin}"',
    ]
    if aghub_bin:
        lines.append(f'AGENTHUB_BIN="{aghub_bin}"')
    out = dst_dir / ".agenthub-runtime"
    _atomic_write(out, "\n".join(lines) + "\n")
    return out


def _write_mcp_wrapper(script_path: Path, runtime_rel: str = "..") -> Path:
    content = f"""#!/usr/bin/env bash
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:${{HOME}}/.local/bin:${{PATH:-/usr/bin:/bin}}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RUNTIME_DIR="$(cd "${{SCRIPT_DIR}}/{runtime_rel}" && pwd)"

if [ -f "${{RUNTIME_DIR}}/.agenthub-runtime" ]; then
  # shellcheck disable=SC1091
  source "${{RUNTIME_DIR}}/.agenthub-runtime"
fi

if [ -n "${{AGENTHUB_BIN:-}}" ] && [ -x "${{AGENTHUB_BIN}}" ]; then
  exec "${{AGENTHUB_BIN}}" mcp "$@"
fi

if [ -n "${{AGENTHUB_PYTHON:-}}" ] && [ -x "${{AGENTHUB_PYTHON}}" ]; then
  exec "${{AGENTHUB_PYTHON}}" -m agenthub.cli.main mcp "$@"
fi

if command -v aghub >/dev/null 2>&1; then
  exec aghub mcp "$@"
fi

echo "AgentHub runtime not found. Re-run 'aghub plugin install all'." >&2
exit 1
"""
    _atomic_write(script_path, content, mode=0o755)
    return script_path


def _write_mcp_cmd_wrapper(script_path: Path, repo_root: Path) -> Path:
    py_bin = Path(sys.executable).resolve()
    aghub_bin = _resolve_aghub_bin(repo_root)
    lines = [
        "@echo off",
        "set PYTHONUTF8=1",
    ]
    if aghub_bin:
        lines.append(f'if exist "{aghub_bin}" ("{aghub_bin}" mcp %* & exit /b %ERRORLEVEL%)')
    lines.append(f'"{py_bin}" -m agenthub.cli.main mcp %*')
    _atomic_write(script_path, "\r\n".join(lines) + "\r\n")
    return script_path


def _install_shared_skill(dst_skill_dir: Path, repo_root: Path) -> Path:
    src = repo_root / "plugins" / "shared" / "skills" / "agenthub" / "SKILL.md"
    if not src.exists():
        src = repo_root / "plugins" / "antigravity" / "skills" / "agenthub" / "SKILL.md"
    dst_skill_dir.mkdir(parents=True, exist_ok=True)
    dst_file = dst_skill_dir / "SKILL.md"
    _atomic_write(dst_file, src.read_text(encoding="utf-8"))
    return dst_file


# ---------- 1. Antigravity ----------

def install_antigravity_plugin(
    target_dir: Path | None = None,
    source_dir: Path | None = None,
    home_dir: Path | None = None,
) -> Path:
    """Install the AgentHub native plugin bundle into Antigravity's global plugins directory."""
    repo_root = find_repo_root()
    src = (source_dir or (repo_root / "plugins" / "antigravity")).expanduser().resolve()
    if not (src / "plugin.json").exists():
        raise FileNotFoundError(f"Plugin template not found at {src}")

    home = (home_dir or Path.home()).expanduser()
    dst = (target_dir or (home / ".gemini" / "config" / "plugins" / "agenthub")).expanduser()
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    _write_runtime_env(dst, repo_root)

    scripts_dir = dst / "scripts"
    if scripts_dir.exists():
        for sh_file in scripts_dir.glob("*.sh"):
            try:
                os.chmod(sh_file, 0o755)
            except OSError:
                pass
    return dst


def uninstall_antigravity_plugin(
    target_dir: Path | None = None,
    home_dir: Path | None = None,
) -> bool:
    home = (home_dir or Path.home()).expanduser()
    dst = (target_dir or (home / ".gemini" / "config" / "plugins" / "agenthub")).expanduser()
    if not dst.exists():
        return False
    shutil.rmtree(dst)
    return True


# ---------- 2. Claude Code ----------

def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _is_claude_agenthub_hook_cmd(cmd: str) -> bool:
    norm = cmd.replace("\\", "/")
    return (
        CLAUDE_HOOK_MARKER in norm
        or "plugins/agenthub/scripts/run-hook.cmd" in norm
        or "agenthub.cli.main hook" in norm
    )


def _strip_claude_agenthub_hooks(entries: Any) -> list[Any]:
    if not isinstance(entries, list):
        return []
    cleaned: list[Any] = []
    for group in entries:
        if not isinstance(group, dict):
            cleaned.append(group)
            continue
        hooks = group.get("hooks")
        if isinstance(hooks, list):
            kept = [
                h
                for h in hooks
                if not (isinstance(h, dict) and _is_claude_agenthub_hook_cmd(str(h.get("command") or "")))
            ]
            if kept:
                new_group = dict(group)
                new_group["hooks"] = kept
                cleaned.append(new_group)
        elif not _is_claude_agenthub_hook_cmd(str(group.get("command") or "")):
            cleaned.append(group)
    return cleaned


def install_claude_code_plugin(home_dir: Path | None = None) -> dict[str, str]:
    """Install Claude Code plugin bundle, ~/.claude.json MCP, ~/.claude/settings.json hooks, and skill."""
    repo_root = find_repo_root()
    home = (home_dir or Path.home()).expanduser()
    src = repo_root / "plugins" / "claude-code"
    plugin_dir = home / ".claude" / "plugins" / "agenthub"
    plugin_dir.parent.mkdir(parents=True, exist_ok=True)
    if plugin_dir.exists():
        shutil.rmtree(plugin_dir)
    shutil.copytree(src, plugin_dir)
    _write_runtime_env(plugin_dir, repo_root)

    for sh_file in (plugin_dir / "scripts").glob("*.sh"):
        try:
            os.chmod(sh_file, 0o755)
        except OSError:
            pass
    if os.name == "nt":
        _write_mcp_cmd_wrapper(plugin_dir / "scripts" / "run-mcp.cmd", repo_root)

    skill_file = _install_shared_skill(home / ".claude" / "skills" / "agenthub", repo_root)

    # Register MCP server in ~/.claude.json without disturbing other keys
    claude_json = home / ".claude.json"
    cj_data = _read_json_dict(claude_json)
    mcp_servers = cj_data.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
    if os.name == "nt":
        mcp_servers["agenthub"] = {
            "command": str(Path(sys.executable).resolve()),
            "args": ["-m", "agenthub.cli.main", "mcp"],
            "env": {"PYTHONUTF8": "1"},
        }
    else:
        mcp_servers["agenthub"] = {
            "command": "bash",
            "args": [str(plugin_dir / "scripts" / "run-mcp.sh")],
        }
    cj_data["mcpServers"] = mcp_servers
    _atomic_write(claude_json, json.dumps(cj_data, indent=2, ensure_ascii=False) + "\n")

    # Register fail-open SessionStart & Stop hooks in ~/.claude/settings.json
    settings_path = home / ".claude" / "settings.json"
    settings_data = _read_json_dict(settings_path)
    hooks = settings_data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}

    hook_script = str(plugin_dir / "scripts" / "run-hook.sh")
    py_posix = Path(sys.executable).resolve().as_posix()
    for event_name, sub_cmd in (("SessionStart", "session-start"), ("Stop", "stop")):
        existing = _strip_claude_agenthub_hooks(hooks.get(event_name))
        hook_cmd = (
            f'"{py_posix}" -m agenthub.cli.main hook {sub_cmd} --agent claude-code'
            if os.name == "nt"
            else f"{hook_script} {sub_cmd}"
        )
        existing.append(
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": hook_cmd,
                        "timeout": 5,
                    }
                ]
            }
        )
        hooks[event_name] = existing

    settings_data["hooks"] = hooks
    _atomic_write(settings_path, json.dumps(settings_data, indent=2, ensure_ascii=False) + "\n")

    return {
        "plugin_dir": str(plugin_dir),
        "claude_json": str(claude_json),
        "settings_json": str(settings_path),
        "skill": str(skill_file),
    }


def uninstall_claude_code_plugin(home_dir: Path | None = None) -> bool:
    home = (home_dir or Path.home()).expanduser()
    changed = False

    plugin_dir = home / ".claude" / "plugins" / "agenthub"
    if plugin_dir.exists():
        shutil.rmtree(plugin_dir)
        changed = True

    skill_dir = home / ".claude" / "skills" / "agenthub"
    if skill_dir.exists():
        shutil.rmtree(skill_dir)
        changed = True

    claude_json = home / ".claude.json"
    if claude_json.exists():
        cj_data = _read_json_dict(claude_json)
        mcp_servers = cj_data.get("mcpServers")
        if isinstance(mcp_servers, dict) and "agenthub" in mcp_servers:
            del mcp_servers["agenthub"]
            _atomic_write(claude_json, json.dumps(cj_data, indent=2, ensure_ascii=False) + "\n")
            changed = True

    settings_path = home / ".claude" / "settings.json"
    if settings_path.exists():
        s_data = _read_json_dict(settings_path)
        hooks = s_data.get("hooks")
        if isinstance(hooks, dict):
            modified_hooks = False
            for event_name in ("SessionStart", "Stop"):
                if event_name in hooks:
                    before = hooks[event_name]
                    after = _strip_claude_agenthub_hooks(before)
                    if after != before:
                        modified_hooks = True
                        if after:
                            hooks[event_name] = after
                        else:
                            del hooks[event_name]
            if modified_hooks:
                if not hooks:
                    del s_data["hooks"]
                _atomic_write(settings_path, json.dumps(s_data, indent=2, ensure_ascii=False) + "\n")
                changed = True

    return changed


# ---------- 3. Codex CLI ----------

_CODEX_BLOCK_RE = re.compile(
    rf"\n?{re.escape(CODEX_TOML_BEGIN)}[\s\S]*?{re.escape(CODEX_TOML_END)}\n?",
    re.MULTILINE,
)


def _escape_toml_str(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"')


def _upsert_codex_mcp_block(config_path: Path, mcp_script: Path) -> None:
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    stripped = _CODEX_BLOCK_RE.sub("\n", existing).rstrip()
    if os.name == "nt":
        py_exe = str(Path(sys.executable).resolve())
        block = (
            f"{CODEX_TOML_BEGIN}\n"
            "[mcp_servers.agenthub]\n"
            f'command = "{_escape_toml_str(py_exe)}"\n'
            'args = ["-m", "agenthub.cli.main", "mcp"]\n'
            f"{CODEX_TOML_END}\n"
        )
    else:
        block = (
            f"{CODEX_TOML_BEGIN}\n"
            "[mcp_servers.agenthub]\n"
            'command = "bash"\n'
            f'args = ["{_escape_toml_str(str(mcp_script))}"]\n'
            f"{CODEX_TOML_END}\n"
        )
    updated = f"{stripped}\n\n{block}" if stripped else block
    # Validate TOML before replacing so we never corrupt ~/.codex/config.toml
    tomllib.loads(updated)
    _atomic_write(config_path, updated)


def _remove_codex_mcp_block(config_path: Path) -> bool:
    if not config_path.exists():
        return False
    existing = config_path.read_text(encoding="utf-8")
    if CODEX_TOML_BEGIN not in existing:
        return False
    updated = _CODEX_BLOCK_RE.sub("\n", existing).strip()
    updated = (updated + "\n") if updated else ""
    if updated:
        tomllib.loads(updated)
    _atomic_write(config_path, updated)
    return True


def install_codex_plugin(home_dir: Path | None = None) -> dict[str, str]:
    """Install Codex MCP config block (preserving existing notify/tables) + Codex & shared skills."""
    repo_root = find_repo_root()
    home = (home_dir or Path.home()).expanduser()
    runtime_dir = home / ".codex" / "agenthub"
    _write_runtime_env(runtime_dir, repo_root)
    mcp_script = _write_mcp_wrapper(runtime_dir / "run-mcp.sh", runtime_rel=".")
    if os.name == "nt":
        _write_mcp_cmd_wrapper(runtime_dir / "run-mcp.cmd", repo_root)

    config_toml = home / ".codex" / "config.toml"
    _upsert_codex_mcp_block(config_toml, mcp_script)

    codex_skill = _install_shared_skill(home / ".codex" / "skills" / "agenthub", repo_root)
    shared_skill = _install_shared_skill(home / ".agents" / "skills" / "agenthub", repo_root)

    return {
        "runtime_dir": str(runtime_dir),
        "config_toml": str(config_toml),
        "codex_skill": str(codex_skill),
        "shared_skill": str(shared_skill),
    }


def uninstall_codex_plugin(home_dir: Path | None = None) -> bool:
    home = (home_dir or Path.home()).expanduser()
    changed = _remove_codex_mcp_block(home / ".codex" / "config.toml")
    for p in (home / ".codex" / "agenthub", home / ".codex" / "skills" / "agenthub"):
        if p.exists():
            shutil.rmtree(p)
            changed = True
    return changed


# ---------- 4. DeepSeek Harness (DSH) ----------

def install_dsh_plugin(home_dir: Path | None = None) -> dict[str, str]:
    """Install non-invasive DSH runtime wrapper + shared skill (never touches DSH AGENTS/MEMORY)."""
    repo_root = find_repo_root()
    home = (home_dir or Path.home()).expanduser()
    runtime_dir = home / ".dsh" / "agenthub"
    _write_runtime_env(runtime_dir, repo_root)
    mcp_script = _write_mcp_wrapper(runtime_dir / "run-mcp.sh", runtime_rel=".")
    if os.name == "nt":
        mcp_cmd = _write_mcp_cmd_wrapper(runtime_dir / "run-mcp.cmd", repo_root)
    else:
        mcp_cmd = mcp_script
    shared_skill = _install_shared_skill(home / ".agents" / "skills" / "agenthub", repo_root)
    return {
        "runtime_dir": str(runtime_dir),
        "mcp_script": str(mcp_cmd),
        "shared_skill": str(shared_skill),
    }


def uninstall_dsh_plugin(home_dir: Path | None = None) -> bool:
    home = (home_dir or Path.home()).expanduser()
    runtime_dir = home / ".dsh" / "agenthub"
    if runtime_dir.exists():
        shutil.rmtree(runtime_dir)
        return True
    return False


# ---------- 4b. GitHub Copilot (`~/.copilot`) ----------

def install_copilot_plugin(home_dir: Path | None = None) -> dict[str, str]:
    """Install non-invasive GitHub Copilot runtime wrapper + skill (`~/.copilot/skills/agenthub`)."""
    repo_root = find_repo_root()
    home = (home_dir or Path.home()).expanduser()
    runtime_dir = home / ".copilot" / "agenthub"
    _write_runtime_env(runtime_dir, repo_root)
    mcp_script = _write_mcp_wrapper(runtime_dir / "run-mcp.sh", runtime_rel=".")
    mcp_cmd = _write_mcp_cmd_wrapper(runtime_dir / "run-mcp.cmd", repo_root) if os.name == "nt" else mcp_script
    skill_file = _install_shared_skill(home / ".copilot" / "skills" / "agenthub", repo_root)
    return {
        "runtime_dir": str(runtime_dir),
        "mcp_script": str(mcp_cmd),
        "skill": str(skill_file),
    }


def uninstall_copilot_plugin(home_dir: Path | None = None) -> bool:
    home = (home_dir or Path.home()).expanduser()
    changed = False
    for p in (home / ".copilot" / "agenthub", home / ".copilot" / "skills" / "agenthub"):
        if p.exists():
            shutil.rmtree(p)
            changed = True
    return changed


# ---------- 5. Universal Background Sync Daemon (macOS launchd / Linux systemd --user) ----------

def _sync_daemon_paths(home: Path) -> dict[str, Path]:
    data_dir = home / ".local" / "share" / "agenthub"
    return {
        "script": data_dir / "run-sync-daemon.sh",
        "win_script": data_dir / "run-sync-daemon.cmd",
        "log": data_dir / "sync-daemon.log",
        "plist": home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist",
        "systemd_service": home / ".config" / "systemd" / "user" / "agenthub-sync.service",
        "systemd_timer": home / ".config" / "systemd" / "user" / "agenthub-sync.timer",
    }


def install_sync_daemon(
    home_dir: Path | None = None,
    *,
    interval_seconds: int = 180,
    load_service: bool = True,
) -> dict[str, Any]:
    """Install periodic fail-open background sync covering Antigravity, Codex, Claude Code, and DSH."""
    repo_root = find_repo_root()
    home = (home_dir or Path.home()).expanduser()
    paths = _sync_daemon_paths(home)
    data_dir = paths["script"].parent
    _write_runtime_env(data_dir, repo_root)

    script_content = """#!/usr/bin/env bash
set -u

export PATH="/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:${PATH:-/usr/bin:/bin}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

if [ -f "${SCRIPT_DIR}/.agenthub-runtime" ]; then
  # shellcheck disable=SC1091
  source "${SCRIPT_DIR}/.agenthub-runtime"
fi

if [ -n "${AGENTHUB_BIN:-}" ] && [ -x "${AGENTHUB_BIN}" ]; then
  exec "${AGENTHUB_BIN}" sync-background --limit 10 --timeout 3 --quiet
fi

if [ -n "${AGENTHUB_PYTHON:-}" ] && [ -x "${AGENTHUB_PYTHON}" ]; then
  exec "${AGENTHUB_PYTHON}" -m agenthub.cli.main sync-background --limit 10 --timeout 3 --quiet
fi

if command -v aghub >/dev/null 2>&1; then
  exec aghub sync-background --limit 10 --timeout 3 --quiet
fi

exit 0
"""
    _atomic_write(paths["script"], script_content, mode=0o755)
    sys_name = platform.system()
    loaded = False

    if sys_name == "Darwin":
        plist_data = {
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": ["bash", str(paths["script"])],
            "StartInterval": max(30, int(interval_seconds)),
            "RunAtLoad": False,
            "StandardOutPath": str(paths["log"]),
            "StandardErrorPath": str(paths["log"]),
            "ProcessType": "Background",
        }
        paths["plist"].parent.mkdir(parents=True, exist_ok=True)
        paths["plist"].write_bytes(plistlib.dumps(plist_data))
        if load_service:
            uid = os.getuid()
            subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"],
                capture_output=True,
                check=False,
            )
            proc = subprocess.run(
                ["launchctl", "bootstrap", f"gui/{uid}", str(paths["plist"])],
                capture_output=True,
                check=False,
            )
            if proc.returncode != 0:
                proc = subprocess.run(
                    ["launchctl", "load", "-w", str(paths["plist"])],
                    capture_output=True,
                    check=False,
                )
            loaded = proc.returncode == 0
        return {
            "platform": "darwin",
            "script": str(paths["script"]),
            "service_file": str(paths["plist"]),
            "interval_seconds": max(30, int(interval_seconds)),
            "loaded": loaded,
        }

    if sys_name == "Windows":
        py_exe = Path(sys.executable).resolve()
        pyw_exe = py_exe.parent / "pythonw.exe"
        runner = pyw_exe if pyw_exe.exists() else py_exe
        win_content = (
            "@echo off\r\n"
            "set PYTHONUTF8=1\r\n"
            f'"{runner}" -m agenthub.cli.main sync-background --limit 10 --timeout 3 --quiet\r\n'
        )
        _atomic_write(paths["win_script"], win_content)
        mins = max(1, (max(30, int(interval_seconds)) + 59) // 60)
        if load_service and shutil.which("schtasks"):
            tr_cmd = f'"{runner}" -m agenthub.cli.main sync-background --limit 10 --timeout 3 --quiet'
            proc = subprocess.run(
                [
                    "schtasks",
                    "/Create",
                    "/F",
                    "/SC",
                    "MINUTE",
                    "/MO",
                    str(mins),
                    "/TN",
                    SCHTASKS_NAME,
                    "/TR",
                    tr_cmd,
                ],
                capture_output=True,
                check=False,
            )
            loaded = proc.returncode == 0
        return {
            "platform": "windows",
            "script": str(paths["win_script"]),
            "service_file": str(paths["win_script"]),
            "interval_seconds": max(30, int(interval_seconds)),
            "loaded": loaded,
        }

    # Linux / Unix systemd --user timer
    service_unit = (
        "[Unit]\n"
        "Description=AgentHub periodic multi-agent incremental sync\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart=/usr/bin/env bash {paths['script']}\n"
    )
    timer_unit = (
        "[Unit]\n"
        "Description=Run AgentHub incremental sync periodically\n\n"
        "[Timer]\n"
        "OnBootSec=60s\n"
        f"OnUnitActiveSec={max(30, int(interval_seconds))}s\n"
        "Persistent=true\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    _atomic_write(paths["systemd_service"], service_unit)
    _atomic_write(paths["systemd_timer"], timer_unit)
    if load_service and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
        proc = subprocess.run(
            ["systemctl", "--user", "enable", "--now", "agenthub-sync.timer"],
            capture_output=True,
            check=False,
        )
        loaded = proc.returncode == 0
    return {
        "platform": sys_name.lower() or "linux",
        "script": str(paths["script"]),
        "service_file": str(paths["systemd_timer"]),
        "interval_seconds": max(30, int(interval_seconds)),
        "loaded": loaded,
    }


def uninstall_sync_daemon(
    home_dir: Path | None = None,
    *,
    unload_service: bool = True,
) -> bool:
    home = (home_dir or Path.home()).expanduser()
    paths = _sync_daemon_paths(home)
    changed = False

    if paths["plist"].exists():
        if unload_service and platform.system() == "Darwin":
            uid = os.getuid()
            subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"],
                capture_output=True,
                check=False,
            )
            subprocess.run(
                ["launchctl", "unload", str(paths["plist"])],
                capture_output=True,
                check=False,
            )
        paths["plist"].unlink(missing_ok=True)
        changed = True

    if paths["systemd_timer"].exists() or paths["systemd_service"].exists():
        if unload_service and shutil.which("systemctl"):
            subprocess.run(
                ["systemctl", "--user", "disable", "--now", "agenthub-sync.timer"],
                capture_output=True,
                check=False,
            )
        paths["systemd_timer"].unlink(missing_ok=True)
        paths["systemd_service"].unlink(missing_ok=True)
        changed = True

    if paths["win_script"].exists():
        if unload_service and platform.system() == "Windows" and shutil.which("schtasks"):
            subprocess.run(
                ["schtasks", "/Delete", "/TN", SCHTASKS_NAME, "/F"],
                capture_output=True,
                check=False,
            )
        paths["win_script"].unlink(missing_ok=True)
        changed = True

    if paths["script"].exists():
        paths["script"].unlink(missing_ok=True)
        changed = True

    return changed


# ---------- 5b. Persistent Auto-Reconnecting SSH Tunnel Daemon ----------

def _ssh_tunnel_daemon_paths(home: Path) -> dict[str, Path]:
    data_dir = home / ".local" / "share" / "agenthub"
    return {
        "script": data_dir / "run-ssh-tunnel.sh",
        "win_script": data_dir / "run-ssh-tunnel.cmd",
        "log": data_dir / "ssh-tunnel.log",
        "plist": home / "Library" / "LaunchAgents" / f"{SSH_TUNNEL_LAUNCHD_LABEL}.plist",
        "systemd_service": home / ".config" / "systemd" / "user" / "agenthub-ssh-tunnel.service",
    }


def install_ssh_tunnel_daemon(
    home_dir: Path | None = None,
    *,
    load_service: bool = True,
) -> dict[str, Any]:
    """Install persistent auto-reconnecting SSH port-forwarding tunnel service."""
    repo_root = find_repo_root()
    home = (home_dir or Path.home()).expanduser()
    paths = _ssh_tunnel_daemon_paths(home)
    data_dir = paths["script"].parent
    _write_runtime_env(data_dir, repo_root)

    script_content = """#!/usr/bin/env bash
set -u

export PATH="/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:${PATH:-/usr/bin:/bin}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

if [ -f "${SCRIPT_DIR}/.agenthub-runtime" ]; then
  # shellcheck disable=SC1091
  source "${SCRIPT_DIR}/.agenthub-runtime"
fi

if [ -n "${AGENTHUB_BIN:-}" ] && [ -x "${AGENTHUB_BIN}" ]; then
  exec "${AGENTHUB_BIN}" tunnel run
fi

if [ -n "${AGENTHUB_PYTHON:-}" ] && [ -x "${AGENTHUB_PYTHON}" ]; then
  exec "${AGENTHUB_PYTHON}" -m agenthub.cli.main tunnel run
fi

if command -v aghub >/dev/null 2>&1; then
  exec aghub tunnel run
fi

exit 0
"""
    _atomic_write(paths["script"], script_content, mode=0o755)
    sys_name = platform.system()
    loaded = False

    if sys_name == "Darwin":
        plist_data = {
            "Label": SSH_TUNNEL_LAUNCHD_LABEL,
            "ProgramArguments": ["bash", str(paths["script"])],
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 5,
            "StandardOutPath": str(paths["log"]),
            "StandardErrorPath": str(paths["log"]),
            "ProcessType": "Background",
        }
        paths["plist"].parent.mkdir(parents=True, exist_ok=True)
        paths["plist"].write_bytes(plistlib.dumps(plist_data))
        if load_service:
            uid = os.getuid()
            subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{SSH_TUNNEL_LAUNCHD_LABEL}"],
                capture_output=True,
                check=False,
            )
            proc = subprocess.run(
                ["launchctl", "bootstrap", f"gui/{uid}", str(paths["plist"])],
                capture_output=True,
                check=False,
            )
            if proc.returncode != 0:
                proc = subprocess.run(
                    ["launchctl", "load", "-w", str(paths["plist"])],
                    capture_output=True,
                    check=False,
                )
            loaded = proc.returncode == 0
        return {
            "platform": "darwin",
            "script": str(paths["script"]),
            "service_file": str(paths["plist"]),
            "loaded": loaded,
        }

    if sys_name == "Windows":
        py_exe = Path(sys.executable).resolve()
        pyw_exe = py_exe.parent / "pythonw.exe"
        runner = pyw_exe if pyw_exe.exists() else py_exe
        win_content = (
            "@echo off\r\n"
            "set PYTHONUTF8=1\r\n"
            f'"{runner}" -m agenthub.cli.main tunnel up --quiet\r\n'
        )
        _atomic_write(paths["win_script"], win_content)
        if load_service and shutil.which("schtasks"):
            tr_cmd = f'"{runner}" -m agenthub.cli.main tunnel up --quiet'
            proc = subprocess.run(
                [
                    "schtasks",
                    "/Create",
                    "/F",
                    "/SC",
                    "ONLOGON",
                    "/TN",
                    SSH_TUNNEL_SCHTASKS_NAME,
                    "/TR",
                    tr_cmd,
                ],
                capture_output=True,
                check=False,
            )
            loaded = proc.returncode == 0
        return {
            "platform": "windows",
            "script": str(paths["win_script"]),
            "service_file": str(paths["win_script"]),
            "loaded": loaded,
        }

    # Linux / Unix systemd --user persistent service
    service_unit = (
        "[Unit]\n"
        "Description=AgentHub persistent SSH local port-forwarding tunnel\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart=/usr/bin/env bash {paths['script']}\n"
        "Restart=on-failure\n"
        "RestartSec=5s\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    _atomic_write(paths["systemd_service"], service_unit)
    if load_service and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
        proc = subprocess.run(
            ["systemctl", "--user", "enable", "--now", "agenthub-ssh-tunnel.service"],
            capture_output=True,
            check=False,
        )
        loaded = proc.returncode == 0
    return {
        "platform": sys_name.lower() or "linux",
        "script": str(paths["script"]),
        "service_file": str(paths["systemd_service"]),
        "loaded": loaded,
    }


def uninstall_ssh_tunnel_daemon(
    home_dir: Path | None = None,
    *,
    unload_service: bool = True,
) -> bool:
    home = (home_dir or Path.home()).expanduser()
    paths = _ssh_tunnel_daemon_paths(home)
    changed = False

    if paths["plist"].exists():
        if unload_service and platform.system() == "Darwin":
            uid = os.getuid()
            subprocess.run(
                ["launchctl", "bootout", f"gui/{uid}/{SSH_TUNNEL_LAUNCHD_LABEL}"],
                capture_output=True,
                check=False,
            )
            subprocess.run(
                ["launchctl", "unload", str(paths["plist"])],
                capture_output=True,
                check=False,
            )
        paths["plist"].unlink(missing_ok=True)
        changed = True

    if paths["systemd_service"].exists():
        if unload_service and shutil.which("systemctl"):
            subprocess.run(
                ["systemctl", "--user", "disable", "--now", "agenthub-ssh-tunnel.service"],
                capture_output=True,
                check=False,
            )
        paths["systemd_service"].unlink(missing_ok=True)
        changed = True

    if paths["win_script"].exists():
        if unload_service and platform.system() == "Windows" and shutil.which("schtasks"):
            subprocess.run(
                ["schtasks", "/Delete", "/TN", SSH_TUNNEL_SCHTASKS_NAME, "/F"],
                capture_output=True,
                check=False,
            )
        paths["win_script"].unlink(missing_ok=True)
        changed = True

    if paths["script"].exists():
        paths["script"].unlink(missing_ok=True)
        changed = True

    if unload_service:
        if stop_ssh_tunnel(ClientConfig(data_dir=home / ".local" / "share" / "agenthub")):
            changed = True

    return changed


# ---------- 6. Unified All-Agent Install / Uninstall / Doctor ----------

def detect_installed_agents(home_dir: Path | None = None) -> list[str]:
    """Detect which supported agent homes exist on this machine."""
    home = (home_dir or Path.home()).expanduser()
    found: list[str] = []
    if (home / ".gemini").exists():
        found.append("antigravity")
    if (home / ".claude").exists() or (home / ".claude.json").exists():
        found.append("claude-code")
    if (home / ".codex").exists():
        found.append("codex")
    if (home / ".dsh").exists():
        found.append("dsh")
    if (home / ".copilot").exists():
        found.append("copilot")
    return found


def install_all_plugins(
    home_dir: Path | None = None,
    *,
    load_service: bool = True,
    interval_seconds: int = 180,
) -> dict[str, Any]:
    """Auto-detect installed agents on this machine and wire AgentHub into every one of them."""
    home = (home_dir or Path.home()).expanduser()
    detected = detect_installed_agents(home)
    results: dict[str, Any] = {}

    if "antigravity" in detected:
        results["antigravity"] = str(install_antigravity_plugin(home_dir=home))
    if "claude-code" in detected:
        results["claude-code"] = install_claude_code_plugin(home_dir=home)
    if "codex" in detected:
        results["codex"] = install_codex_plugin(home_dir=home)
    if "dsh" in detected:
        results["dsh"] = install_dsh_plugin(home_dir=home)
    if "copilot" in detected:
        results["copilot"] = install_copilot_plugin(home_dir=home)

    results["sync-daemon"] = install_sync_daemon(
        home_dir=home,
        interval_seconds=interval_seconds,
        load_service=load_service,
    )

    cfg_path = (home / ".config" / "agenthub" / "config.toml") if home_dir is not None else None
    cfg = load_client_config(cfg_path)
    if cfg.ssh_target.strip():
        results["ssh-tunnel"] = install_ssh_tunnel_daemon(
            home_dir=home,
            load_service=load_service,
        )

    return {"detected": detected, "installed": results}


def uninstall_all_plugins(
    home_dir: Path | None = None,
    *,
    unload_service: bool = True,
) -> dict[str, bool]:
    home = (home_dir or Path.home()).expanduser()
    res = {
        "antigravity": uninstall_antigravity_plugin(home_dir=home),
        "claude-code": uninstall_claude_code_plugin(home_dir=home),
        "codex": uninstall_codex_plugin(home_dir=home),
        "dsh": uninstall_dsh_plugin(home_dir=home),
        "copilot": uninstall_copilot_plugin(home_dir=home),
        "sync-daemon": uninstall_sync_daemon(home_dir=home, unload_service=unload_service),
        "ssh-tunnel": uninstall_ssh_tunnel_daemon(home_dir=home, unload_service=unload_service),
    }
    shared_skill = home / ".agents" / "skills" / "agenthub"
    if shared_skill.exists():
        shutil.rmtree(shared_skill)
        res["shared-skill"] = True
    return res


def collect_plugin_doctor(
    cfg: ClientConfig,
    client_factory: Any,
    plugin_dir: Path | None = None,
    *,
    home_dir: Path | None = None,
    local_db: bool = False,
) -> dict[str, Any]:
    """Inspect config, server health, outbox backlog, and all agent plugin integrations."""
    home = (home_dir or Path.home()).expanduser()
    pdir = (plugin_dir or (home / ".gemini" / "config" / "plugins" / "agenthub")).expanduser()
    expected_ag_files = [
        "plugin.json",
        "mcp_config.json",
        "hooks.json",
        "rules/AGENTS.md",
        "skills/agenthub/SKILL.md",
        "scripts/run-mcp.sh",
        "scripts/run-hook.sh",
    ]
    missing_ag = [rel for rel in expected_ag_files if not (pdir / rel).exists()]

    # Claude Code status
    cj_data = _read_json_dict(home / ".claude.json")
    claude_mcp_ok = isinstance(cj_data.get("mcpServers"), dict) and "agenthub" in cj_data["mcpServers"]
    cs_data = _read_json_dict(home / ".claude" / "settings.json")
    cs_hooks = cs_data.get("hooks") if isinstance(cs_data.get("hooks"), dict) else {}
    claude_hooks_ok = (
        any(_is_claude_agenthub_hook_cmd(json.dumps(e)) for e in cs_hooks.get("SessionStart", []))
        and any(_is_claude_agenthub_hook_cmd(json.dumps(e)) for e in cs_hooks.get("Stop", []))
    )
    claude_skill_ok = (home / ".claude" / "skills" / "agenthub" / "SKILL.md").exists()

    # Codex status
    codex_cfg_path = home / ".codex" / "config.toml"
    codex_mcp_ok = False
    if codex_cfg_path.exists():
        try:
            codex_data = tomllib.loads(codex_cfg_path.read_text(encoding="utf-8"))
            codex_mcp_ok = isinstance(codex_data.get("mcp_servers"), dict) and "agenthub" in codex_data["mcp_servers"]
        except Exception:
            codex_mcp_ok = False
    codex_skill_ok = (home / ".codex" / "skills" / "agenthub" / "SKILL.md").exists()

    # DSH & shared skill status
    dsh_wrapper_ok = (
        (home / ".dsh" / "agenthub" / "run-mcp.cmd").exists()
        if os.name == "nt"
        else (home / ".dsh" / "agenthub" / "run-mcp.sh").exists()
    )
    shared_skill_ok = (home / ".agents" / "skills" / "agenthub" / "SKILL.md").exists()

    # GitHub Copilot status
    copilot_wrapper_ok = (
        (home / ".copilot" / "agenthub" / "run-mcp.cmd").exists()
        if os.name == "nt"
        else (home / ".copilot" / "agenthub" / "run-mcp.sh").exists()
    )
    copilot_skill_ok = (home / ".copilot" / "skills" / "agenthub" / "SKILL.md").exists()

    # Background sync daemon status
    daemon_paths = _sync_daemon_paths(home)
    ssh_daemon_paths = _ssh_tunnel_daemon_paths(home)
    sys_name = platform.system()
    if sys_name == "Windows":
        daemon_installed = daemon_paths["win_script"].exists()
        daemon_service_file = daemon_paths["win_script"]
        ssh_daemon_installed = ssh_daemon_paths["win_script"].exists()
        ssh_daemon_service_file = ssh_daemon_paths["win_script"]
    elif sys_name == "Darwin":
        daemon_installed = daemon_paths["script"].exists() and daemon_paths["plist"].exists()
        daemon_service_file = daemon_paths["plist"]
        ssh_daemon_installed = ssh_daemon_paths["script"].exists() and ssh_daemon_paths["plist"].exists()
        ssh_daemon_service_file = ssh_daemon_paths["plist"]
    else:
        daemon_installed = daemon_paths["script"].exists() and daemon_paths["systemd_timer"].exists()
        daemon_service_file = daemon_paths["systemd_timer"]
        ssh_daemon_installed = (
            ssh_daemon_paths["script"].exists() and ssh_daemon_paths["systemd_service"].exists()
        )
        ssh_daemon_service_file = ssh_daemon_paths["systemd_service"]

    health: dict[str, Any] | None = None
    health_error: str | None = None
    if local_db:
        health = {"status": "ok", "mode": "local_db"}
    else:
        try:
            c = client_factory(cfg, local_db=False, timeout=3.0)
            health = c._request("GET", "/api/health")
        except Exception as exc:
            health_error = str(exc)

    ssh_tunnel_report = inspect_ssh_tunnel(cfg)
    ssh_tunnel_report["daemon_installed"] = ssh_daemon_installed
    ssh_tunnel_report["service_file"] = str(ssh_daemon_service_file)

    return {
        "config_path": str(cfg.config_path),
        "config_exists": cfg.config_path.exists(),
        "server_url": cfg.server_url,
        "host_id": cfg.host_id,
        "token_configured": bool(cfg.token),
        "exclude_paths": list(cfg.exclude_paths),
        "ssh_tunnel": ssh_tunnel_report,
        "outbox_pending": count_outbox(get_outbox_dir(cfg.data_dir)),
        "server_reachable": health is not None,
        "server_health": health,
        "server_error": health_error,
        "antigravity_plugin_dir": str(pdir),
        "antigravity_plugin_installed": pdir.exists() and not missing_ag,
        "antigravity_missing_files": missing_ag,
        "integrations": {
            "antigravity": {
                "installed": pdir.exists() and not missing_ag,
                "dir": str(pdir),
                "missing_files": missing_ag,
            },
            "claude-code": {
                "installed": claude_mcp_ok and claude_hooks_ok and claude_skill_ok,
                "mcp": claude_mcp_ok,
                "hooks": claude_hooks_ok,
                "skill": claude_skill_ok,
            },
            "codex": {
                "installed": codex_mcp_ok and codex_skill_ok,
                "mcp": codex_mcp_ok,
                "skill": codex_skill_ok,
            },
            "dsh": {
                "installed": dsh_wrapper_ok and shared_skill_ok,
                "mcp_wrapper": dsh_wrapper_ok,
                "shared_skill": shared_skill_ok,
            },
            "copilot": {
                "installed": copilot_wrapper_ok and copilot_skill_ok,
                "mcp_wrapper": copilot_wrapper_ok,
                "skill": copilot_skill_ok,
            },
            "sync-daemon": {
                "installed": daemon_installed,
                "service_file": str(daemon_service_file),
            },
            "ssh-tunnel": {
                "installed": ssh_daemon_installed,
                "configured": ssh_tunnel_report["configured"],
                "local_port_open": ssh_tunnel_report["local_port_open"],
                "service_file": str(ssh_daemon_service_file),
            },
        },
    }
