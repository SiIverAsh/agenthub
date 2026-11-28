"""Tests for the AgentHub stdio JSON-RPC 2.0 MCP server."""

import io
import json
from pathlib import Path

from agenthub.config import ClientConfig
from agenthub.mcp.server import run_mcp_stdio
from agenthub.storage.sqlite_store import SQLiteStore


def test_mcp_stdio_roundtrip_local_db(tmp_path: Path):
    data_dir = tmp_path / "mcp_data"
    store = SQLiteStore(data_dir)
    store.seed_demo_paper_draft()

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "list_projects", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "search_sessions", "arguments": {"query": "CHAIR_S"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "inspect_node",
                "arguments": {"node_id": "S3", "max_turns": 10},
            },
        },
    ]

    in_buf = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    out_buf = io.StringIO()

    cfg = ClientConfig(data_dir=data_dir)
    run_mcp_stdio(cfg, local_db=True, stdin=in_buf, stdout=out_buf)

    responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert len(responses) == 5  # notification produces no response

    # 1. initialize
    assert responses[0]["id"] == 1
    assert responses[0]["result"]["serverInfo"]["name"] == "agenthub"

    # 2. tools/list
    tool_names = {t["name"] for t in responses[1]["result"]["tools"]}
    assert {
        "open_agenthub",
        "list_projects",
        "project_status",
        "get_project_tree",
        "inspect_node",
        "search_sessions",
        "edit_node",
        "create_merge_node",
        "sync_session",
    }.issubset(tool_names)
    assert "checkout_context" not in tool_names

    # 3. list_projects
    projs = json.loads(responses[2]["result"]["content"][0]["text"])
    assert len(projs) == 1
    assert projs[0]["name"] == "paper_draft"

    # 4. search_sessions
    hits = json.loads(responses[3]["result"]["content"][0]["text"])
    assert any(h["short_label"] == "S3" for h in hits)

    # 5. inspect_node returns ancestry and dirty patch details
    detail = json.loads(responses[4]["result"]["content"][0]["text"])
    assert [n["short_label"] for n in detail["ancestry"]] == ["S1", "S2", "S3"]
    assert "tables/ablation_main.tex" in (detail["dirty_patch"] or "")


def test_mcp_max_turns_zero_and_invalid_json_type_resilience(tmp_path: Path):
    data_dir = tmp_path / "mcp_edge"
    store = SQLiteStore(data_dir)
    store.seed_demo_paper_draft()

    lines = [
        "[]",  # non-object JSON must return -32600 instead of crashing
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "inspect_node", "arguments": {"node_id": "S1", "max_turns": 0}},
            }
        ),
    ]
    in_buf = io.StringIO("\n".join(lines) + "\n")
    out_buf = io.StringIO()
    run_mcp_stdio(ClientConfig(data_dir=data_dir), local_db=True, stdin=in_buf, stdout=out_buf)

    responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert len(responses) == 2
    assert responses[0]["error"]["code"] == -32600
    node_data = json.loads(responses[1]["result"]["content"][0]["text"])
    assert node_data["transcript"] == []
    assert node_data["transcript_truncated"] is True


def test_mcp_http_mode_encodes_hash_in_node_label(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    from agenthub.mcp.server import MCPHandler
    from agenthub.server.app import create_app

    app = create_app(data_dir=tmp_path / "mcp_http", auth_token="secret_tok")
    app.state.store.seed_demo_paper_draft()
    tc = TestClient(app)

    handler = MCPHandler(ClientConfig(server_url="http://testserver", token="secret_tok"), local_db=False)

    def _fake_api_get(path: str, params=None):
        resp = tc.get(path, params=params, headers={"Authorization": "Bearer secret_tok"})
        assert resp.status_code == 200, f"Unexpected {resp.status_code} for {path}: {resp.text}"
        return resp.json()

    monkeypatch.setattr(handler, "_api_get", _fake_api_get)
    res = handler.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "inspect_node", "arguments": {"node_id": "PR #12"}},
        }
    )
    assert res is not None and res["result"]["isError"] is False
    parsed = json.loads(res["result"]["content"][0]["text"])
    assert parsed["short_label"] == "PR #12"


def test_mcp_app_resources_and_sidebar_entrypoints(tmp_path: Path):
    data_dir = tmp_path / "mcp_app_data"
    store = SQLiteStore(data_dir)
    store.seed_demo_paper_draft()

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "resources/read",
            "params": {"uri": "ui://agenthub/app.html"},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "open_agenthub", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "app_bootstrap", "arguments": {}},
        },
    ]
    in_buf = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    out_buf = io.StringIO()
    run_mcp_stdio(ClientConfig(data_dir=data_dir), local_db=True, stdin=in_buf, stdout=out_buf)
    responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert len(responses) == 6

    # 1. initialize declares resources capability
    assert "resources" in responses[0]["result"]["capabilities"]

    # 2. open_agenthub exposes aux_pane + global entrypoints and ui:// resourceUri
    tools_by_name = {t["name"]: t for t in responses[1]["result"]["tools"]}
    open_tool = tools_by_name["open_agenthub"]
    assert open_tool["_meta"]["ui"]["resourceUri"] == "ui://agenthub/app.html"
    entrypoints = open_tool["_meta"]["com.google.antigravity/ui"]["entrypoints"]
    assert {ep["type"] for ep in entrypoints} == {"aux_pane", "global"}
    assert tools_by_name["app_bootstrap"]["_meta"]["ui"]["visibility"] == ["app"]

    # 3. resources/list & resources/read serve self-contained HTML under 10 MiB
    resources = responses[2]["result"]["resources"]
    assert any(r["uri"] == "ui://agenthub/app.html" and r["mimeType"] == "text/html;profile=mcp-app" for r in resources)
    content = responses[3]["result"]["contents"][0]
    assert content["mimeType"] == "text/html;profile=mcp-app"
    assert "<!DOCTYPE html>" in content["text"]
    assert len(content["text"].encode("utf-8")) < 10 * 1024 * 1024

    # 4. open_agenthub works with empty {} arguments and returns structuredContent
    assert responses[4]["result"]["isError"] is False
    assert responses[4]["result"]["structuredContent"]["initial_view"] == "graph"

    # 5. app_bootstrap returns health + projects
    boot = responses[5]["result"]["structuredContent"]
    assert boot["health"]["status"] == "ok"
    assert len(boot["projects"]) == 1
    assert boot["projects"][0]["name"] == "paper_draft"
