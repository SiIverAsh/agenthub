"""Tests for Phase 1 plugin loop: push-one, offline outbox, hooks, MCP write tools, and plugin install."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from fastapi.testclient import TestClient

from agenthub.adapters.antigravity import AntigravityAdapter
from agenthub.adapters.claude_code import ClaudeCodeAdapter
from agenthub.adapters.codex import CodexAdapter
from agenthub.cli import main as cli_main
from agenthub.config import ClientConfig, is_path_excluded, load_client_config, save_client_config
from agenthub.mcp.server import MCPHandler
from agenthub.models import SessionPushBatchRequest, SessionPushItem, TranscriptTurn
from agenthub.outbox import count_outbox, get_outbox_dir
from agenthub.plugin_ops import (
    collect_plugin_doctor,
    handle_session_start_hook,
    handle_stop_hook,
    install_all_plugins,
    install_antigravity_plugin,
    uninstall_all_plugins,
    uninstall_antigravity_plugin,
)
from agenthub.server.app import create_app
from agenthub.storage.sqlite_store import SQLiteStore
from agenthub.sync_one import sync_single_session


def _write_antigravity_transcript(path: Path, *, user_text: str, agent_text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-11-28T10:00:00Z",
                "content": f"<USER_REQUEST>\n{user_text}\n</USER_REQUEST>",
            }
        ),
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": "2026-11-28T10:01:00Z",
                "model": "gemini-4",
                "content": agent_text,
            }
        ),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_exclude_paths_config_roundtrip_and_matching(tmp_path: Path):
    secret_dir = tmp_path / "private_work"
    secret_dir.mkdir()
    sub_dir = secret_dir / "repo_a"
    sub_dir.mkdir()
    other_dir = tmp_path / "public_repo"
    other_dir.mkdir()

    cfg_path = tmp_path / "config.toml"
    cfg = ClientConfig(
        server_url="http://127.0.0.1:8765",
        token="aghub_tok",
        host_id="MacBook",
        data_dir=tmp_path / "data",
        config_path=cfg_path,
        exclude_paths=[str(secret_dir)],
    )
    save_client_config(cfg)
    loaded = load_client_config(cfg_path)
    assert loaded.exclude_paths == [str(secret_dir)]
    assert is_path_excluded(sub_dir, loaded.exclude_paths) is True
    assert is_path_excluded(other_dir, loaded.exclude_paths) is False


def test_sync_single_session_redacts_before_outbox_and_flushes(tmp_path: Path):
    data_dir = tmp_path / "hub_data"
    store = SQLiteStore(data_dir)
    proj = tmp_path / "demo_workspace"
    proj.mkdir()

    raw_secret = "sk-proj-1234567890abcdefghijklmnopQRSTUVWX"
    tf = _write_antigravity_transcript(
        tmp_path / "transcripts" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl",
        user_text=f"Please test using key {raw_secret}",
        agent_text="Tested and rotated key.",
    )
    cfg = ClientConfig(host_id="MacBook", data_dir=data_dir)

    # 1. Offline push queues redacted payload in outbox with 0600 permissions
    def _failing_push(_batch: SessionPushBatchRequest):
        raise RuntimeError("Connection refused")

    res_q = sync_single_session(
        cfg,
        _failing_push,
        session_id="conv-1",
        agent="antigravity",
        transcript_path=tf,
        cwd=str(proj),
        queue_on_error=True,
    )
    assert res_q.status == "queued"
    assert res_q.redaction_count >= 1
    assert res_q.outbox_remaining == 1

    outbox_dir = get_outbox_dir(data_dir)
    queued_files = list(outbox_dir.glob("*.json"))
    assert len(queued_files) == 1
    q_mode = stat.S_IMODE(queued_files[0].stat().st_mode)
    if os.name == "nt":
        assert (q_mode & stat.S_IREAD) and (q_mode & stat.S_IWRITE)
    else:
        assert q_mode == 0o600
    queued_raw = queued_files[0].read_text(encoding="utf-8")
    assert raw_secret not in queued_raw
    assert "[REDACTED:" in queued_raw

    # 2. Online push of a second session flushes the queued first session too
    tf2 = _write_antigravity_transcript(
        tmp_path / "transcripts" / "conv-2" / ".system_generated" / "logs" / "transcript.jsonl",
        user_text="Second session summary",
        agent_text="All checks passed.",
    )
    res_ok = sync_single_session(
        cfg,
        lambda batch: store.push_sessions(batch).model_dump(),
        session_id="conv-2",
        agent="antigravity",
        transcript_path=tf2,
        cwd=str(proj),
        debounce_seconds=60.0,
    )
    assert res_ok.status == "pushed"
    assert res_ok.created is True
    assert res_ok.outbox_flushed == 1
    assert res_ok.outbox_remaining == 0
    assert count_outbox(outbox_dir) == 0
    assert store.stats()["nodes"] == 2

    # 3. Immediate repeat push within debounce window is skipped
    res_deb = sync_single_session(
        cfg,
        lambda batch: store.push_sessions(batch).model_dump(),
        session_id="conv-2",
        agent="antigravity",
        transcript_path=tf2,
        cwd=str(proj),
        debounce_seconds=60.0,
    )
    assert res_deb.status == "skipped_debounced"


def test_hooks_session_start_and_stop(tmp_path: Path):
    data_dir = tmp_path / "hook_data"
    store = SQLiteStore(data_dir)
    proj = tmp_path / "shared_proj"
    proj.mkdir()

    # Push a session from *local* host only -> SessionStart stays silent
    cfg = ClientConfig(host_id="MacBook", data_dir=data_dir)
    from agenthub.git_anchor import resolve_project_anchor

    anchor = resolve_project_anchor(proj)
    store.push_sessions(
        SessionPushBatchRequest(
            sessions=[
                SessionPushItem(
                    project_id=anchor.project_id,
                    project_name=anchor.name,
                    host_id="MacBook",
                    local_path=str(proj),
                    agent="antigravity",
                    source_session_id="local-1",
                    title="Local work",
                    transcript=[TranscriptTurn(role="user", text="hi")],
                )
            ]
        )
    )
    silent = handle_session_start_hook(
        {"workspacePaths": [str(proj)]},
        cfg,
        cli_main.HubClient,
        local_db=True,
    )
    assert silent == {}

    # Add a session from another host with a dirty patch -> SessionStart injects concise alert
    store.push_sessions(
        SessionPushBatchRequest(
            sessions=[
                SessionPushItem(
                    project_id=anchor.project_id,
                    project_name=anchor.name,
                    host_id="Lab-4090",
                    local_path="/data/shared_proj",
                    agent="codex",
                    source_session_id="remote-1",
                    title="Finished ablation run",
                    dirty_patch="diff --git a/a.py b/a.py\n+x = 1\n",
                    transcript=[TranscriptTurn(role="user", text="run ablation")],
                )
            ]
        )
    )
    alert = handle_session_start_hook(
        {"workspacePaths": [str(proj)]},
        cfg,
        cli_main.HubClient,
        local_db=True,
    )
    assert "injectSteps" in alert
    msg_obj = alert["injectSteps"][0]["systemMessage"]
    assert "Lab-4090" in msg_obj["systemMessage"]
    assert "dirty patch" in msg_obj["systemMessage"].lower()
    assert "user_markdown" in msg_obj["metadata"]

    # Stop hook spawns detached push-one for normal completion and skips USER_CANCELED
    spawned: list[list[str]] = []

    def _fake_spawn(cmd, **kwargs):
        spawned.append(list(cmd))
        assert kwargs.get("start_new_session") is True
        return None

    out_cancel = handle_stop_hook(
        {
            "conversationId": "conv-abc",
            "terminationReason": "USER_CANCELED",
            "workspacePaths": [str(proj)],
        },
        cfg,
        spawn_fn=_fake_spawn,
    )
    assert out_cancel == {}
    assert spawned == []

    out_ok = handle_stop_hook(
        {
            "conversationId": "conv-abc",
            "transcriptPath": str(tmp_path / "t.jsonl"),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "workspacePaths": [str(proj)],
        },
        cfg,
        spawn_fn=_fake_spawn,
    )
    assert out_ok == {}
    assert len(spawned) == 1
    assert "push-one" in spawned[0]
    assert "conv-abc" in spawned[0]
    assert "--queue-on-error" in spawned[0]


def test_mcp_write_tools_and_token_hot_reload(tmp_path: Path, monkeypatch):
    # 1. Local DB mode: edit_node, create_merge_node, sync_session
    data_dir = tmp_path / "mcp_write_data"
    store = SQLiteStore(data_dir)
    store.seed_demo_paper_draft()
    cfg = ClientConfig(host_id="MacBook", data_dir=data_dir)
    handler = MCPHandler(cfg, local_db=True)

    edit_resp = handler.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "edit_node",
                "arguments": {
                    "node_id": "S3",
                    "handoff_summary": "Verified ablation table numbers.",
                    "todos": ["Run final camera-ready build"],
                    "status": "paused",
                },
            },
        }
    )
    assert edit_resp and edit_resp["result"]["isError"] is False
    edited = json.loads(edit_resp["result"]["content"][0]["text"])
    assert edited["handoff_summary"] == "Verified ablation table numbers."
    assert edited["todos"] == ["Run final camera-ready build"]
    assert edited["status"] == "paused"

    merge_resp = handler.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "create_merge_node",
                "arguments": {
                    "project_id": "paper_draft",
                    "parent_ids": ["S3", "S4"],
                    "title": "Synthesize ablation + writing branches",
                    "handoff_summary": "Ready for final submission.",
                },
            },
        }
    )
    assert merge_resp and merge_resp["result"]["isError"] is False
    merged = json.loads(merge_resp["result"]["content"][0]["text"])
    assert merged["is_merge"] is True

    proj = tmp_path / "sync_proj"
    proj.mkdir()
    tf = _write_antigravity_transcript(
        tmp_path / "conv-sync" / ".system_generated" / "logs" / "transcript.jsonl",
        user_text="Sync this conversation",
        agent_text="Synced cleanly.",
    )
    sync_resp = handler.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "sync_session",
                "arguments": {
                    "session_id": "conv-sync",
                    "transcript_path": str(tf),
                    "cwd": str(proj),
                },
            },
        }
    )
    assert sync_resp and sync_resp["result"]["isError"] is False
    synced = json.loads(sync_resp["result"]["content"][0]["text"])
    assert synced["status"] == "pushed"
    assert synced["created"] is True

    # 2. HTTP mode 401 token hot-reload from config.toml
    app = create_app(data_dir=tmp_path / "mcp_http_reload", auth_token="aghub_rotated_new")
    app.state.store.seed_demo_paper_draft()
    tc = TestClient(app)

    cfg_path = tmp_path / "reload_cfg.toml"
    save_client_config(
        ClientConfig(
            server_url="http://testserver",
            token="aghub_rotated_new",
            host_id="MacBook",
            data_dir=tmp_path / "mcp_http_reload",
            config_path=cfg_path,
        )
    )
    http_handler = MCPHandler(
        ClientConfig(
            server_url="http://testserver",
            token="aghub_stale_old",
            host_id="MacBook",
            config_path=cfg_path,
        ),
        local_db=False,
    )

    class _FakeHttpxClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def request(self, method, url, headers=None, params=None, content=None):
            path = url.replace("http://testserver", "")
            return tc.request(method, path, headers=headers, params=params, content=content)

    monkeypatch.setattr("agenthub.mcp.server.httpx.Client", _FakeHttpxClient)
    projs = http_handler._api_get("/api/projects")
    assert len(projs) == 1
    assert http_handler.cfg.token == "aghub_rotated_new"


def test_plugin_install_doctor_and_uninstall(tmp_path: Path):
    target_dir = tmp_path / "plugins" / "agenthub"
    installed = install_antigravity_plugin(target_dir=target_dir)
    assert installed == target_dir
    assert (target_dir / "plugin.json").exists()
    assert (target_dir / "mcp_config.json").exists()
    assert (target_dir / "hooks.json").exists()
    assert (target_dir / "rules" / "AGENTS.md").exists()
    assert (target_dir / "skills" / "agenthub" / "SKILL.md").exists()
    assert (target_dir / ".agenthub-runtime").exists()

    # Validate plugin.json only uses documented top-level keys
    manifest = json.loads((target_dir / "plugin.json").read_text(encoding="utf-8"))
    allowed_keys = {
        "name",
        "displayName",
        "version",
        "description",
        "logo",
        "suggestedPrompts",
        "author",
        "homepage",
        "repository",
        "disabled",
    }
    assert set(manifest.keys()).issubset(allowed_keys)
    assert manifest["name"] == "agenthub"
    assert (target_dir / manifest["logo"]).exists()

    cfg = ClientConfig(data_dir=tmp_path / "data", config_path=tmp_path / "cfg.toml")
    report = collect_plugin_doctor(cfg, cli_main.HubClient, plugin_dir=target_dir, local_db=True)
    assert report["antigravity_plugin_installed"] is True
    assert report["antigravity_missing_files"] == []
    assert report["server_reachable"] is True

    assert uninstall_antigravity_plugin(target_dir=target_dir) is True
    assert not target_dir.exists()


def test_antigravity_adapter_scan_single_skips_zero_user_turns(tmp_path: Path):
    tf = tmp_path / "subagent.jsonl"
    tf.write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": "2026-11-28T10:00:00Z",
                "content": "Internal subagent output only",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    adapter = AntigravityAdapter(brain_dir=tmp_path, use_live_service=False)
    assert adapter.scan_single("sub-1", transcript_path=tf, cwd_hint=str(tmp_path)) is None


def test_all_agent_plugin_install_preserves_existing_configs_and_uninstalls_cleanly(tmp_path: Path):
    import tomllib

    home = tmp_path / "home"
    (home / ".gemini" / "config").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".dsh").mkdir(parents=True)

    # Seed pre-existing configs that MUST NOT be clobbered
    (home / ".claude.json").write_text(
        json.dumps({"otherKey": 123, "mcpServers": {"existing_srv": {"command": "echo"}}}),
        encoding="utf-8",
    )
    (home / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "theme": "dark",
                "hooks": {
                    "Stop": [{"hooks": [{"type": "command", "command": "/usr/bin/true"}]}]
                },
            }
        ),
        encoding="utf-8",
    )
    (home / ".codex" / "config.toml").write_text(
        'notify = ["/bin/echo", "turn-ended"]\n\n[mcp_servers.node_repl]\ncommand = "node"\n',
        encoding="utf-8",
    )
    (home / ".dsh" / "AGENTS.md").write_text("# Keep DSH persona untouched\n", encoding="utf-8")

    res = install_all_plugins(home_dir=home, load_service=False)
    assert set(res["detected"]) == {"antigravity", "claude-code", "codex", "dsh"}

    # Verify Codex preserved notify + node_repl and added valid [mcp_servers.agenthub]
    codex_cfg = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert codex_cfg["notify"] == ["/bin/echo", "turn-ended"]
    assert "node_repl" in codex_cfg["mcp_servers"]
    assert "agenthub" in codex_cfg["mcp_servers"]
    assert (home / ".codex" / "skills" / "agenthub" / "SKILL.md").exists()

    # Verify Claude Code preserved existing MCP & Stop hook while adding AgentHub
    cj = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert cj["otherKey"] == 123
    assert set(cj["mcpServers"].keys()) == {"existing_srv", "agenthub"}
    cs = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert cs["theme"] == "dark"
    assert len(cs["hooks"]["Stop"]) == 2
    assert len(cs["hooks"]["SessionStart"]) == 1

    # Verify DSH untouched and shared skill installed
    assert (home / ".dsh" / "AGENTS.md").read_text(encoding="utf-8") == "# Keep DSH persona untouched\n"
    assert (home / ".dsh" / "agenthub" / "run-mcp.sh").exists()
    assert (home / ".agents" / "skills" / "agenthub" / "SKILL.md").exists()

    # Doctor reports all 5 integrations installed
    cfg = ClientConfig(data_dir=tmp_path / "data", config_path=tmp_path / "cfg.toml")
    report = collect_plugin_doctor(cfg, cli_main.HubClient, home_dir=home, local_db=True)
    for key in ("antigravity", "claude-code", "codex", "dsh", "sync-daemon"):
        assert report["integrations"][key]["installed"] is True, f"{key} not installed: {report}"

    # Clean uninstall restores pre-existing configs without losing user entries
    uninstall_all_plugins(home_dir=home, unload_service=False)
    codex_after = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert codex_after["notify"] == ["/bin/echo", "turn-ended"]
    assert "node_repl" in codex_after["mcp_servers"]
    assert "agenthub" not in codex_after["mcp_servers"]
    cj_after = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert set(cj_after["mcpServers"].keys()) == {"existing_srv"}
    cs_after = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert len(cs_after["hooks"]["Stop"]) == 1
    assert "SessionStart" not in cs_after["hooks"]


def test_claude_code_hooks_and_single_session_adapters(tmp_path: Path):
    data_dir = tmp_path / "cc_data"
    store = SQLiteStore(data_dir)
    proj = tmp_path / "cc_proj"
    proj.mkdir()

    from agenthub.git_anchor import resolve_project_anchor

    anchor = resolve_project_anchor(proj)
    store.push_sessions(
        SessionPushBatchRequest(
            sessions=[
                SessionPushItem(
                    project_id=anchor.project_id,
                    project_name=anchor.name,
                    host_id="Remote-GPU",
                    local_path="/data/cc_proj",
                    agent="deepseek",
                    source_session_id="r-1",
                    title="Remote eval",
                    transcript=[TranscriptTurn(role="user", text="eval")],
                )
            ]
        )
    )
    cfg = ClientConfig(host_id="MacBook", data_dir=data_dir)
    cc_out = handle_session_start_hook(
        {"session_id": "cc-1", "cwd": str(proj)},
        cfg,
        cli_main.HubClient,
        agent="claude-code",
        local_db=True,
    )
    assert cc_out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "Remote-GPU" in cc_out["hookSpecificOutput"]["additionalContext"]
    assert "checkout_context" not in cc_out["hookSpecificOutput"]["additionalContext"]

    # Claude Code Stop hook parses snake_case session_id / transcript_path
    spawned: list[list[str]] = []
    handle_stop_hook(
        {"session_id": "cc-99", "transcript_path": "/tmp/cc-99.jsonl", "cwd": str(proj)},
        cfg,
        agent="claude-code",
        spawn_fn=lambda cmd, **kw: spawned.append(list(cmd)),
    )
    assert len(spawned) == 1
    assert "--agent" in spawned[0] and "claude-code" in spawned[0] and "cc-99" in spawned[0]

    # ClaudeCodeAdapter.scan_single and CodexAdapter.scan_single parse direct files
    cc_file = tmp_path / "cc-99.jsonl"
    cc_file.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "cc-99",
                "cwd": str(proj),
                "timestamp": "2026-11-28T10:00:00Z",
                "message": {"content": "Check Claude single parse"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cc_sess = ClaudeCodeAdapter().scan_single("cc-99", transcript_path=cc_file)
    assert cc_sess is not None and cc_sess.source_session_id == "cc-99"

    cx_file = tmp_path / "rollout-cx-1.jsonl"
    cx_file.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"id": "cx-1", "cwd": str(proj)}}),
                json.dumps(
                    {
                        "type": "response_item",
                        "timestamp": "2026-11-28T10:00:00Z",
                        "payload": {"type": "message", "role": "user", "content": "Check Codex single parse"},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    cx_sess = CodexAdapter().scan_single("cx-1", transcript_path=cx_file)
    assert cx_sess is not None and cx_sess.source_session_id == "cx-1"


def test_windows_hook_marker_cleanup_and_drive_uri_decode():
    from agenthub.adapters.antigravity import _decode_file_uri
    from agenthub.plugin_ops import _strip_claude_agenthub_hooks

    assert _decode_file_uri("file:///C:/Users/demo/repo/") == "C:/Users/demo/repo"
    assert _decode_file_uri("C:\\Users\\demo\\repo") == "C:\\Users\\demo\\repo"

    entries = [
        {"hooks": [{"type": "command", "command": "/usr/bin/true"}]},
        {
            "hooks": [
                {
                    "type": "command",
                    "command": '"C:/repo/.venv/Scripts/python.exe" -m agenthub.cli.main hook stop --agent claude-code',
                }
            ]
        },
        {
            "hooks": [
                {
                    "type": "command",
                    "command": r"C:\Users\me\.claude\plugins\agenthub\scripts\run-hook.cmd stop",
                }
            ]
        },
    ]
    cleaned = _strip_claude_agenthub_hooks(entries)
    assert cleaned == [{"hooks": [{"type": "command", "command": "/usr/bin/true"}]}]


def test_outbox_isolates_poison_pill_and_sync_one_rejects_4xx(tmp_path: Path):
    from agenthub.outbox import (
        NonRetryablePushError,
        enqueue_session,
        flush_outbox,
        get_deadletter_dir,
    )

    data_dir = tmp_path / "hub_poison"
    outbox_dir = get_outbox_dir(data_dir)
    store = SQLiteStore(data_dir)

    good1 = SessionPushItem(
        project_id="dir:test_outbox",
        project_name="test_outbox",
        host_id="MacBook",
        agent="antigravity",
        source_session_id="good-1",
        title="Good 1",
        transcript=[TranscriptTurn(role="user", text="ok 1")],
    )
    poison = SessionPushItem(
        node_id="node_poison_bad",
        project_id="dir:test_outbox",
        project_name="test_outbox",
        host_id="MacBook",
        agent="antigravity",
        source_session_id="poison-sess",
        title="Poison pill",
        transcript=[TranscriptTurn(role="user", text="bad")],
    )
    good2 = SessionPushItem(
        project_id="dir:test_outbox",
        project_name="test_outbox",
        host_id="MacBook",
        agent="antigravity",
        source_session_id="good-2",
        title="Good 2",
        transcript=[TranscriptTurn(role="user", text="ok 2")],
    )
    enqueue_session(outbox_dir, good1)
    enqueue_session(outbox_dir, poison)
    enqueue_session(outbox_dir, good2)
    assert count_outbox(outbox_dir) == 3

    def _selective_push(batch: SessionPushBatchRequest):
        if any(s.source_session_id == "poison-sess" for s in batch.sessions):
            raise NonRetryablePushError("HTTP 409: Conflicting node_id")
        return store.push_sessions(batch).model_dump()

    flushed, remaining = flush_outbox(outbox_dir, _selective_push, batch_size=10)
    assert flushed == 2
    assert remaining == 0
    assert count_outbox(outbox_dir) == 0
    assert store.stats()["nodes"] == 2
    dead_files = list(get_deadletter_dir(outbox_dir).glob("*.json"))
    assert len(dead_files) == 1

    # sync_single_session must NOT enqueue non-retryable 4xx rejections into outbox
    proj = tmp_path / "proj_rej"
    proj.mkdir()
    tf = _write_antigravity_transcript(
        tmp_path / "conv-rej" / ".system_generated" / "logs" / "transcript.jsonl",
        user_text="Trigger 409",
        agent_text="Rejected.",
    )
    cfg = ClientConfig(host_id="MacBook", data_dir=data_dir)
    res_rej = sync_single_session(
        cfg,
        lambda _b: (_ for _ in ()).throw(NonRetryablePushError("HTTP 409: Conflict")),
        session_id="conv-rej",
        agent="antigravity",
        transcript_path=tf,
        cwd=str(proj),
        queue_on_error=True,
    )
    assert res_rej.status == "rejected"
    assert count_outbox(outbox_dir) == 0
