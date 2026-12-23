"""Zero-bloat JSON-RPC 2.0 MCP server over stdio for AgentHub."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote, urlparse

import httpx

from agenthub import __version__
from agenthub.config import ClientConfig, load_client_config
from agenthub.models import MergeNodeRequest, SessionPushBatchRequest, UpdateNodeRequest
from agenthub.outbox import NonRetryablePushError
from agenthub.ssh_tunnel import ensure_ssh_tunnel, should_auto_tunnel
from agenthub.storage.sqlite_store import SQLiteStore
from agenthub.sync_one import sync_single_session

PROTOCOL_VERSION = "2024-11-05"
APP_URI = "ui://agenthub/app.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
DEFAULT_APP_HTML_PATH = Path(__file__).parent / "static" / "app.html"

RESOURCES: list[dict[str, Any]] = [
    {
        "uri": APP_URI,
        "name": "AgentHub Session Tree",
        "description": "Interactive cross-host, multi-agent session DAG, host tree, search, and node inspector.",
        "mimeType": APP_MIME_TYPE,
        "_meta": {
            "ui": {
                "prefersBorder": False,
            }
        },
    }
]


def _load_app_html() -> str:
    override = os.environ.get("AGENTHUB_APP_HTML", "").strip()
    path = Path(override).expanduser() if override else DEFAULT_APP_HTML_PATH
    if not path.exists():
        raise FileNotFoundError(
            f"AgentHub MCP App HTML not found at {path}. Run `npm --prefix ui/mcp-app run build`."
        )
    return path.read_text(encoding="utf-8")


def _encode_project_path(project_id: str) -> str:
    return "/".join(quote(seg, safe="") for seg in project_id.split("/"))

TOOLS: list[dict[str, Any]] = [
    {
        "name": "open_agenthub",
        "title": "AgentHub",
        "description": "Open the interactive AgentHub cross-host session tree UI (演进树 / 归属树) in the sidebar or side pane.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "Optional project ID or name to focus initially.",
                },
                "node_id": {
                    "type": "string",
                    "description": "Optional node ID or short label (e.g., S3) to select initially.",
                },
                "view": {
                    "type": "string",
                    "enum": ["graph", "hosts"],
                    "default": "graph",
                    "description": "Initial view mode: 'graph' (演进树) or 'hosts' (归属树).",
                },
            },
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "ui/resourceUri": APP_URI,
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "AgentHub"},
                    {"type": "global", "title": "AgentHub"},
                ]
            },
        },
    },
    {
        "name": "app_bootstrap",
        "description": "App-only bootstrap helper returning AgentHub server health and tracked projects in one roundtrip.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {"visibility": ["app"]},
        },
    },
    {
        "name": "list_projects",
        "description": "List all tracked project folders/repositories in AgentHub with host and session counts.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "project_status",
        "description": "Get concise cross-host status for a project: online/offline hosts, recent sessions, branches, and pending dirty patches.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "Project ID (e.g., git:root_...) or project name (e.g., paper_draft).",
                },
                "limit": {"type": "integer", "default": 5},
            },
            "required": ["project_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_project_tree",
        "description": "Fetch the full GitHub-style session DAG (hosts, nodes, lanes, edges, branches) for a project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "Project ID or project name.",
                },
            },
            "required": ["project_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "inspect_node",
        "description": "Inspect a specific session node (even from an offline host): summary, todos, files, dirty patch, and redacted transcript excerpt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {
                    "type": "string",
                    "description": "Node ID or short label (e.g., S3, PR #12, or node_...).",
                },
                "max_turns": {
                    "type": "integer",
                    "default": 20,
                    "description": "Maximum number of transcript turns to include.",
                },
            },
            "required": ["node_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_sessions",
        "description": "Full-text search across all synced agent sessions from all hosts (including offline hosts).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords."},
                "project_id": {"type": "string"},
                "host_id": {"type": "string"},
                "agent": {"type": "string"},
                "limit": {"type": "integer", "default": 15},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "edit_node",
        "description": "Update a session node's title, summary, status, branch, or todos.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {
                    "type": "string",
                    "description": "Node ID or short label (e.g., S3 or node_...).",
                },
                "title": {"type": "string"},
                "handoff_summary": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["done", "running", "paused", "merged", "archived"],
                },
                "branch": {"type": "string"},
                "todos": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["node_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_merge_node",
        "description": "Create a Merge node uniting multiple branch session nodes into one milestone.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "Project ID or project name.",
                },
                "parent_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "Parent node IDs or short labels (e.g., ['S2', 'S3']).",
                },
                "title": {"type": "string"},
                "branch": {"type": "string", "default": "main"},
                "handoff_summary": {"type": "string", "default": ""},
                "todos": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "agent": {"type": "string", "default": "antigravity"},
                "host_id": {"type": "string"},
            },
            "required": ["project_id", "parent_ids", "title"],
            "additionalProperties": False,
        },
    },
    {
        "name": "sync_session",
        "description": "Incrementally redact and push a single local agent session (e.g. current Antigravity conversation) to AgentHub, queueing offline if unreachable.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Source session / conversation ID.",
                },
                "agent": {"type": "string", "default": "antigravity"},
                "transcript_path": {"type": "string"},
                "cwd": {"type": "string"},
                "include_dirty": {"type": "boolean", "default": False},
                "queue_on_error": {"type": "boolean", "default": True},
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
]


class MCPHandler:
    """Handles MCP JSON-RPC requests backed by either remote HTTP API or local SQLiteStore."""

    def __init__(self, cfg: ClientConfig, local_db: bool = False) -> None:
        self.cfg = cfg
        self.local_db = local_db
        self._store = SQLiteStore(cfg.data_dir) if local_db else None

    def _reload_config(self) -> bool:
        """Hot-reload server_url, token, host_id, and SSH tunnel settings from config file."""
        if not self.cfg.config_path or not self.cfg.config_path.exists():
            return False
        try:
            fresh = load_client_config(self.cfg.config_path)
        except Exception:
            return False
        changed = False
        if fresh.server_url and fresh.server_url != self.cfg.server_url:
            self.cfg.server_url = fresh.server_url
            changed = True
        if fresh.token and fresh.token != self.cfg.token:
            self.cfg.token = fresh.token
            changed = True
        if fresh.host_id and fresh.host_id != self.cfg.host_id:
            self.cfg.host_id = fresh.host_id
        for attr in (
            "ssh_target",
            "ssh_port",
            "ssh_remote_host",
            "ssh_remote_port",
            "ssh_identity_file",
            "ssh_auto_tunnel",
        ):
            new_val = getattr(fresh, attr)
            if new_val != getattr(self.cfg, attr):
                setattr(self.cfg, attr, new_val)
                changed = True
        return changed

    def _api_request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        content: str | None = None,
    ) -> Any:
        tunnel_error: str | None = None
        for attempt in range(2):
            url = f"{self.cfg.server_url.rstrip('/')}{path}"
            host = (urlparse(url).hostname or "").lower()
            trust_env = host not in ("127.0.0.1", "localhost", "::1")
            headers: dict[str, str] = {}
            if content is not None:
                headers["Content-Type"] = "application/json"
            if self.cfg.token:
                headers["Authorization"] = f"Bearer {self.cfg.token}"
            try:
                with httpx.Client(timeout=20.0, trust_env=trust_env) as client:
                    resp = client.request(method, url, headers=headers, params=params, content=content)
            except httpx.ConnectError as exc:
                if attempt == 0:
                    reloaded = self._reload_config()
                    if should_auto_tunnel(self.cfg):
                        tun = ensure_ssh_tunnel(self.cfg, connect_timeout=5.0)
                        if tun.ok:
                            continue
                        tunnel_error = tun.error
                    if reloaded:
                        continue
                suffix = f"（自动 SSH 隧道失败: {tunnel_error}）" if tunnel_error else ""
                raise RuntimeError(f"无法连接 {self.cfg.server_url}{suffix}: {exc}") from exc
            if resp.status_code == 401 and attempt == 0 and self._reload_config():
                continue
            if resp.status_code in (400, 404, 409, 422):
                raise NonRetryablePushError(f"HTTP {resp.status_code}: {resp.text}")
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text}")
            return resp.json()
        raise RuntimeError("HTTP 401: Unauthorized")

    def _api_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._api_request("GET", path, params=params)

    def _push_batch(self, batch: SessionPushBatchRequest) -> dict[str, Any]:
        if self._store:
            return self._store.push_sessions(batch).model_dump()
        return self._api_request("POST", "/api/nodes/push", content=batch.model_dump_json())

    def _call_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name == "open_agenthub":
            view = str(args.get("view") or "graph")
            if view not in ("graph", "hosts"):
                view = "graph"
            return {
                "initial_project_id": args.get("project_id") or None,
                "initial_node_id": args.get("node_id") or None,
                "initial_view": view,
                "server_url": self.cfg.server_url,
                "host_id": self.cfg.host_id,
                "local_db": self.local_db,
            }

        if name == "app_bootstrap":
            if self._store:
                health: dict[str, Any] = {
                    "status": "ok",
                    "version": __version__,
                    "auth_required": False,
                    "stats": self._store.stats(),
                }
                projects = [p.model_dump() for p in self._store.list_projects()]
            else:
                health = self._api_get("/api/health")
                projects = self._api_get("/api/projects")
            return {
                "health": health,
                "projects": projects,
                "host_id": self.cfg.host_id,
                "server_url": self.cfg.server_url,
            }

        if name == "list_projects":
            if self._store:
                return [p.model_dump() for p in self._store.list_projects()]
            return self._api_get("/api/projects")

        if name == "project_status":
            pid = str(args["project_id"])
            limit = int(args.get("limit", 5))
            if self._store:
                return self._store.get_project_status(pid, recent_limit=limit).model_dump()
            return self._api_get(f"/api/projects/{_encode_project_path(pid)}/status", params={"limit": limit})

        if name == "get_project_tree":
            pid = str(args["project_id"])
            if self._store:
                return self._store.get_project_graph(pid).model_dump()
            return self._api_get(f"/api/projects/{_encode_project_path(pid)}/graph")

        if name == "inspect_node":
            nid = str(args["node_id"])
            max_turns = int(args.get("max_turns", 20))
            if self._store:
                data = self._store.get_node_detail(nid).model_dump()
            else:
                data = self._api_get(f"/api/nodes/{quote(nid, safe='')}")
            turns = data.get("transcript") or []
            if max_turns <= 0:
                if turns:
                    data["transcript"] = []
                    data["transcript_truncated"] = True
            elif len(turns) > max_turns:
                data["transcript"] = turns[-max_turns:]
                data["transcript_truncated"] = True
            return data

        if name == "search_sessions":
            query = str(args["query"])
            project_id = args.get("project_id")
            host_id = args.get("host_id")
            agent = args.get("agent")
            limit = int(args.get("limit", 15))
            if self._store:
                return [
                    h.model_dump()
                    for h in self._store.search_sessions(query, project_id, host_id, agent, limit)
                ]
            params: dict[str, Any] = {"q": query, "limit": limit}
            if project_id:
                params["project_id"] = project_id
            if host_id:
                params["host_id"] = host_id
            if agent:
                params["agent"] = agent
            return self._api_get("/api/search", params=params)

        if name == "edit_node":
            nid = str(args["node_id"])
            req = UpdateNodeRequest(
                title=args.get("title"),
                handoff_summary=args.get("handoff_summary"),
                status=args.get("status"),
                branch=args.get("branch"),
                todos=args.get("todos"),
            )
            if (
                req.title is None
                and req.handoff_summary is None
                and req.status is None
                and req.branch is None
                and req.todos is None
            ):
                raise ValueError("Provide at least one field to update (title, handoff_summary, status, branch, todos).")
            if self._store:
                return self._store.update_node(nid, req).model_dump()
            return self._api_request(
                "PATCH",
                f"/api/nodes/{quote(nid, safe='')}",
                content=req.model_dump_json(exclude_none=True),
            )

        if name == "create_merge_node":
            req = MergeNodeRequest(
                project_id=str(args["project_id"]),
                parent_ids=[str(p).strip() for p in (args.get("parent_ids") or []) if str(p).strip()],
                host_id=str(args.get("host_id") or self.cfg.host_id),
                agent=str(args.get("agent") or "antigravity"),
                branch=str(args.get("branch") or "main"),
                title=str(args["title"]),
                handoff_summary=str(args.get("handoff_summary") or ""),
                todos=[str(t) for t in (args.get("todos") or [])],
                files=[str(f) for f in (args.get("files") or [])],
            )
            if self._store:
                return self._store.create_merge_node(req).model_dump()
            return self._api_request("POST", "/api/nodes/merge", content=req.model_dump_json())

        if name == "sync_session":
            res = sync_single_session(
                self.cfg,
                self._push_batch,
                session_id=str(args["session_id"]),
                agent=str(args.get("agent") or "antigravity"),
                transcript_path=args.get("transcript_path"),
                cwd=args.get("cwd"),
                include_dirty=bool(args.get("include_dirty", False)),
                queue_on_error=bool(args.get("queue_on_error", True)),
            )
            return res.to_dict()

        raise ValueError(f"Unknown tool: {name}")

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")

        # Notifications have no id and expect no response
        if req_id is None:
            return None

        try:
            if method == "initialize":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {}, "resources": {}},
                        "serverInfo": {"name": "agenthub", "version": __version__},
                    },
                }

            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "resources/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": RESOURCES}}

            if method == "resources/read":
                params = msg.get("params") or {}
                uri = str(params.get("uri") or "")
                if uri != APP_URI:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
                    }
                html_text = _load_app_html()
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [
                            {
                                "uri": APP_URI,
                                "mimeType": APP_MIME_TYPE,
                                "text": html_text,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                }

            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

            if method == "tools/call":
                params = msg.get("params") or {}
                tool_name = str(params.get("name", ""))
                tool_args = params.get("arguments") or {}
                result = self._call_tool(tool_name, tool_args)
                if tool_name == "open_agenthub" and isinstance(result, dict):
                    focus_parts = [
                        p
                        for p in (
                            f"project={result['initial_project_id']}" if result.get("initial_project_id") else "",
                            f"node={result['initial_node_id']}" if result.get("initial_node_id") else "",
                        )
                        if p
                    ]
                    suffix = f" ({', '.join(focus_parts)})" if focus_parts else ""
                    text_out = f"Opened AgentHub session tree UI{suffix}."
                else:
                    text_out = json.dumps(result, indent=2, ensure_ascii=False)
                payload_out: dict[str, Any] = {
                    "content": [{"type": "text", "text": text_out}],
                    "isError": False,
                }
                if isinstance(result, dict):
                    payload_out["structuredContent"] = result
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": payload_out,
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            if method == "tools/call":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }


def run_mcp_stdio(
    cfg: ClientConfig,
    local_db: bool = False,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    """Run line-delimited JSON-RPC loop over stdio."""
    if os.name == "nt":
        for flag, stream in ((stdin, sys.stdin), (stdout, sys.stdout)):
            if flag is None and hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    handler = MCPHandler(cfg, local_db=local_db)

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
            out_stream.write(json.dumps(err) + "\n")
            out_stream.flush()
            continue

        if not isinstance(msg, dict):
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
            }
            out_stream.write(json.dumps(err) + "\n")
            out_stream.flush()
            continue

        resp = handler.handle_message(msg)
        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
