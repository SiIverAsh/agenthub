"""`aghub` CLI: serve, init, scan, push, push-one, import-file, status, tree, search, edit, merge, heartbeat, backup, plugin, mcp."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
import uvicorn

from agenthub import __version__
from agenthub.adapters import ADAPTER_REGISTRY, load_generic_file
from agenthub.adapters.base import scanned_to_push_item
from agenthub.config import (
    ClientConfig,
    DEFAULT_DATA_DIR,
    DEFAULT_SERVER_URL,
    default_host_id,
    default_os_label,
    generate_token,
    is_path_excluded,
    load_client_config,
    save_client_config,
)
from agenthub.git_anchor import capture_dirty_patch, resolve_project_anchor, write_project_anchor
from agenthub.models import (
    BindProjectPathRequest,
    HostHeartbeatRequest,
    MergeNodeRequest,
    MergeProjectsRequest,
    ProjectGraphResponse,
    ProjectStatusResponse,
    SearchHit,
    SessionPushBatchRequest,
    SessionPushItem,
    UpdateNodeRequest,
)
from agenthub.outbox import NonRetryablePushError, count_outbox, flush_outbox, get_outbox_dir
from agenthub.plugin_ops import (
    collect_plugin_doctor,
    handle_session_start_hook,
    handle_stop_hook,
    install_all_plugins,
    install_antigravity_plugin,
    install_claude_code_plugin,
    install_codex_plugin,
    install_copilot_plugin,
    install_dsh_plugin,
    install_ssh_tunnel_daemon,
    install_sync_daemon,
    uninstall_all_plugins,
    uninstall_antigravity_plugin,
    uninstall_claude_code_plugin,
    uninstall_codex_plugin,
    uninstall_copilot_plugin,
    uninstall_dsh_plugin,
    uninstall_ssh_tunnel_daemon,
    uninstall_sync_daemon,
)
from agenthub.redactor import redact_session_item
from agenthub.server.app import create_app
from agenthub.ssh_tunnel import (
    ensure_ssh_tunnel,
    inspect_ssh_tunnel,
    run_ssh_tunnel_foreground,
    should_auto_tunnel,
    stop_ssh_tunnel,
)
from agenthub.storage.sqlite_store import SQLiteStore
from agenthub.sync_one import sync_single_session


def _encode_project_path(project_id: str) -> str:
    return "/".join(quote(seg, safe="") for seg in project_id.split("/"))


def _safe_filename_segment(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw.strip()).strip("._")
    return cleaned or "node"


def _is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


class HubClient:
    """Thin client talking to either remote AgentHub HTTP API or local SQLiteStore."""

    def __init__(self, cfg: ClientConfig, local_db: bool = False, timeout: float = 60.0) -> None:
        self.cfg = cfg
        self.local_db = local_db
        self.timeout = timeout
        self._store = SQLiteStore(cfg.data_dir) if local_db else None

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.cfg.token:
            h["Authorization"] = f"Bearer {self.cfg.token}"
        return h

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.cfg.server_url.rstrip('/')}{path}"
        trust_env = not _is_loopback_url(url)
        tunnel_err: str | None = None
        try:
            with httpx.Client(timeout=self.timeout, trust_env=trust_env) as client:
                resp = client.request(method, url, headers=self._headers(), **kwargs)
        except httpx.ConnectError as exc:
            if should_auto_tunnel(self.cfg):
                tun = ensure_ssh_tunnel(
                    self.cfg, connect_timeout=min(max(float(self.timeout), 0.5), 5.0)
                )
                if tun.ok:
                    try:
                        with httpx.Client(timeout=self.timeout, trust_env=trust_env) as client:
                            resp = client.request(method, url, headers=self._headers(), **kwargs)
                    except httpx.ConnectError as retry_exc:
                        raise RuntimeError(
                            f"Cannot connect to AgentHub at {self.cfg.server_url} "
                            f"(SSH tunnel to {self.cfg.ssh_target} is open on {tun.local_host}:{tun.local_port}, "
                            f"but remote {tun.remote_host}:{tun.remote_port} refused connection): {retry_exc}"
                        ) from retry_exc
                else:
                    tunnel_err = tun.error
                    raise RuntimeError(
                        f"Cannot connect to AgentHub at {self.cfg.server_url} "
                        f"(auto SSH tunnel to {self.cfg.ssh_target} failed: {tunnel_err}): {exc}"
                    ) from exc
            else:
                hint = (
                    " (check that your SSH tunnel or local `aghub serve` is running)"
                    if not trust_env
                    else ""
                )
                raise RuntimeError(
                    f"Cannot connect to AgentHub at {self.cfg.server_url}{hint}: {exc}"
                ) from exc
        if resp.status_code in (400, 404, 409, 422):
            raise NonRetryablePushError(f"AgentHub API {resp.status_code}: {resp.text}")
        if resp.status_code >= 400:
            raise RuntimeError(f"AgentHub API {resp.status_code}: {resp.text}")
        return resp.json()

    def push_batch(self, batch: SessionPushBatchRequest) -> dict[str, Any]:
        if self._store:
            return self._store.push_sessions(batch).model_dump()
        return self._request("POST", "/api/nodes/push", content=batch.model_dump_json())

    def heartbeat(self, req: HostHeartbeatRequest) -> dict[str, Any]:
        if self._store:
            return self._store.record_heartbeat(req).model_dump()
        return self._request("POST", "/api/hosts/heartbeat", content=req.model_dump_json())

    def list_projects(self) -> list[dict[str, Any]]:
        if self._store:
            return [p.model_dump() for p in self._store.list_projects()]
        return self._request("GET", "/api/projects")

    def get_graph(self, project_id: str) -> ProjectGraphResponse:
        if self._store:
            return self._store.get_project_graph(project_id)
        data = self._request("GET", f"/api/projects/{_encode_project_path(project_id)}/graph")
        return ProjectGraphResponse.model_validate(data)

    def get_status(self, project_id: str, limit: int = 5) -> ProjectStatusResponse:
        if self._store:
            return self._store.get_project_status(project_id, recent_limit=limit)
        data = self._request(
            "GET",
            f"/api/projects/{_encode_project_path(project_id)}/status",
            params={"limit": limit},
        )
        return ProjectStatusResponse.model_validate(data)

    def search(
        self,
        query: str,
        project_id: str | None = None,
        host_id: str | None = None,
        agent: str | None = None,
        limit: int = 20,
    ) -> list[SearchHit]:
        if self._store:
            return self._store.search_sessions(query, project_id, host_id, agent, limit)
        params: dict[str, Any] = {"q": query, "limit": limit}
        if project_id:
            params["project_id"] = project_id
        if host_id:
            params["host_id"] = host_id
        if agent:
            params["agent"] = agent
        data = self._request("GET", "/api/search", params=params)
        return [SearchHit.model_validate(x) for x in data]

    def update_node(self, node_ref: str, req: UpdateNodeRequest) -> dict[str, Any]:
        if self._store:
            return self._store.update_node(node_ref, req).model_dump()
        return self._request(
            "PATCH",
            f"/api/nodes/{quote(node_ref, safe='')}",
            content=req.model_dump_json(exclude_none=True),
        )

    def merge(self, req: MergeNodeRequest) -> dict[str, Any]:
        if self._store:
            return self._store.create_merge_node(req).model_dump()
        return self._request("POST", "/api/nodes/merge", content=req.model_dump_json())

    def bind_path(self, req: BindProjectPathRequest) -> dict[str, Any]:
        if self._store:
            return self._store.bind_project_path(req).model_dump()
        return self._request("POST", "/api/projects/bind", content=req.model_dump_json())

    def merge_projects(self, req: MergeProjectsRequest) -> dict[str, Any]:
        if self._store:
            return self._store.merge_projects(req).model_dump()
        return self._request("POST", "/api/projects/merge", content=req.model_dump_json())

    def delete_node(self, node_ref: str) -> dict[str, Any]:
        if self._store:
            return self._store.delete_node(node_ref)
        return self._request("DELETE", f"/api/nodes/{quote(node_ref, safe='')}")

    def delete_project(self, project_ref: str) -> dict[str, Any]:
        if self._store:
            return self._store.delete_project(project_ref)
        return self._request("DELETE", f"/api/projects/{_encode_project_path(project_ref)}")

    def seed_demo(self) -> ProjectGraphResponse:
        if self._store:
            return self._store.seed_demo_paper_draft()
        data = self._request("POST", "/api/demo/seed")
        return ProjectGraphResponse.model_validate(data)


def _scan_and_redact(
    agents: list[str],
    host_id: str,
    project_path: Path | None,
    limit: int | None,
    include_dirty: bool,
) -> tuple[list[SessionPushItem], Counter[str]]:
    raw_items: list[SessionPushItem] = []
    redactions: Counter[str] = Counter()
    seen_adapter_cls: set[type] = set()

    for agent_name in agents:
        cls = ADAPTER_REGISTRY.get(agent_name)
        if not cls:
            print(f"[warn] Unknown agent adapter: {agent_name}", file=sys.stderr)
            continue
        if cls in seen_adapter_cls:
            continue
        seen_adapter_cls.add(cls)
        adapter = cls()
        scanned = adapter.scan(project_filter=project_path, limit=limit)
        for sess in scanned:
            item = scanned_to_push_item(
                sess,
                host_id=host_id,
                project_override=project_path,
                include_dirty_patch=False,
            )
            raw_items.append(item)

    # Attach uncommitted dirty patch only to the most recent session per project
    if include_dirty and raw_items:
        latest_idx_by_project: dict[str, int] = {}
        for idx, it in enumerate(raw_items):
            if not it.local_path:
                continue
            prev_idx = latest_idx_by_project.get(it.project_id)
            cur_ts = it.ended_at or it.started_at or ""
            if prev_idx is None:
                latest_idx_by_project[it.project_id] = idx
            else:
                prev_ts = raw_items[prev_idx].ended_at or raw_items[prev_idx].started_at or ""
                if cur_ts >= prev_ts:
                    latest_idx_by_project[it.project_id] = idx

        patch_cache: dict[str, str | None] = {}
        for idx in latest_idx_by_project.values():
            lpath = raw_items[idx].local_path
            if not lpath:
                continue
            if lpath not in patch_cache:
                patch_cache[lpath] = capture_dirty_patch(lpath)
            if patch_cache[lpath]:
                raw_items[idx] = raw_items[idx].model_copy(update={"dirty_patch": patch_cache[lpath]})

    items: list[SessionPushItem] = []
    for item in raw_items:
        cleaned, counts = redact_session_item(item)
        redactions.update(counts)
        items.append(cleaned)

    return items, redactions


def _resolve_project_candidates(raw: str | None) -> list[str]:
    if not raw:
        anchor = resolve_project_anchor(Path.cwd())
        cands = [anchor.project_id]
        if anchor.project_id.startswith("dir:") and anchor.name and anchor.name not in cands:
            cands.append(anchor.name)
        return cands
    p = Path(raw).expanduser()
    if p.exists():
        anchor = resolve_project_anchor(p)
        cands = [anchor.project_id]
        if anchor.project_id.startswith("dir:") and anchor.name and anchor.name not in cands:
            cands.append(anchor.name)
        return cands
    return [raw]


def _resolve_project_arg(raw: str | None) -> str:
    return _resolve_project_candidates(raw)[0]


def _cmd_serve(args: argparse.Namespace) -> int:
    token = args.token
    if args.init_token and not token and not os.environ.get("AGENTHUB_TOKEN"):
        token = generate_token()
        print(f"Generated AgentHub Bearer Token:\n  {token}", file=sys.stderr)
    app = create_app(
        data_dir=args.data_dir,
        auth_token=token,
        online_window_seconds=args.online_window,
    )
    if args.seed_demo:
        app.state.store.seed_demo_paper_draft()
        print("Seeded demo repository: paper_draft", file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token is not None:
        cfg.token = args.token
    if args.generate_token:
        cfg.token = generate_token()
    if args.host_id:
        cfg.host_id = args.host_id
    if args.data_dir:
        cfg.data_dir = Path(args.data_dir).expanduser()
    if args.exclude_path is not None:
        cfg.exclude_paths = [p.strip() for p in args.exclude_path if p.strip()]
    if getattr(args, "no_ssh", False):
        cfg.ssh_target = ""
        cfg.ssh_port = None
        cfg.ssh_identity_file = ""
    elif args.ssh is not None:
        cfg.ssh_target = args.ssh.strip()
    if args.ssh_port is not None:
        cfg.ssh_port = args.ssh_port if args.ssh_port > 0 else None
    if args.ssh_remote_host:
        cfg.ssh_remote_host = args.ssh_remote_host.strip()
    if args.ssh_remote_port is not None:
        cfg.ssh_remote_port = args.ssh_remote_port
    if args.ssh_identity is not None:
        cfg.ssh_identity_file = args.ssh_identity.strip()
    if args.auto_tunnel is not None:
        cfg.ssh_auto_tunnel = bool(args.auto_tunnel)

    saved = save_client_config(cfg)
    print(f"Saved config to {saved}")
    print(f"  server_url : {cfg.server_url}")
    print(f"  host_id    : {cfg.host_id}")
    print(f"  data_dir   : {cfg.data_dir}")
    print(f"  token      : {'(set)' if cfg.token else '(empty)'}")
    if cfg.ssh_target:
        port_part = f" (port {cfg.ssh_port})" if cfg.ssh_port else ""
        print(
            f"  ssh_tunnel : {cfg.ssh_target}{port_part} -> "
            f"{cfg.ssh_remote_host}:{cfg.ssh_remote_port} (auto={cfg.ssh_auto_tunnel})"
        )
    if cfg.exclude_paths:
        print(f"  excludes   : {', '.join(cfg.exclude_paths)}")
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    host_id = args.host_id or cfg.host_id
    agents = [a.strip() for a in args.agents.split(",") if a.strip()]
    project_path = Path(args.project).expanduser() if args.project else None
    eff_limit = None if (args.all or not args.limit or args.limit <= 0) else args.limit

    items, redactions = _scan_and_redact(
        agents=agents,
        host_id=host_id,
        project_path=project_path,
        limit=eff_limit,
        include_dirty=False,
    )

    if args.json:
        print(json.dumps([i.model_dump() for i in items], indent=2, ensure_ascii=False))
        return 0

    by_project: dict[str, list[SessionPushItem]] = {}
    for item in items:
        by_project.setdefault(f"{item.project_name} ({item.project_id})", []).append(item)

    print(f"Dry-run scan complete on host '{host_id}': {len(items)} session(s) across {len(by_project)} project(s).")
    if redactions:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(redactions.items()))
        print(f"Secrets detected & redacted client-side: {summary}")
    for proj_label, plist in sorted(by_project.items()):
        print(f"\n📁 {proj_label} [{len(plist)} sessions]")
        for s in plist[:15]:
            ts = (s.ended_at or "")[:16]
            print(f"  - [{s.agent}] {ts} | {s.branch} | {s.title} ({len(s.transcript)} turns)")
        if len(plist) > 15:
            print(f"  ... and {len(plist) - 15} more")
    return 0


def _cmd_push(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    host_id = args.host_id or cfg.host_id
    agents = [a.strip() for a in args.agents.split(",") if a.strip()]
    project_path = Path(args.project).expanduser() if args.project else None
    eff_limit = None if (args.all or not args.limit or args.limit <= 0) else args.limit

    items, redactions = _scan_and_redact(
        agents=agents,
        host_id=host_id,
        project_path=project_path,
        limit=eff_limit,
        include_dirty=args.include_dirty,
    )

    if args.dry_run:
        print(f"[dry-run] Would push {len(items)} session(s) to {cfg.server_url}.")
        if redactions:
            print("[dry-run] Redactions:", dict(redactions))
        return 0

    if not items:
        print("No sessions found to push.")
        return 0

    # Sort chronologically by last run time across all items before chunking so earlier nodes land first
    items.sort(key=lambda s: (s.ended_at or s.started_at or "", s.started_at or "", s.source_session_id))

    client = HubClient(cfg, local_db=args.local_db)
    batch_size = max(1, int(args.batch_size))
    total_batches = (len(items) + batch_size - 1) // batch_size
    total_created = 0
    total_updated = 0
    total_skipped = 0

    for idx in range(0, len(items), batch_size):
        chunk = items[idx : idx + batch_size]
        batch_num = idx // batch_size + 1
        resp = client.push_batch(
            SessionPushBatchRequest(sessions=chunk, infer_git_edges=not args.no_infer_edges)
        )
        total_created += int(resp["created_count"])
        total_updated += int(resp["updated_count"])
        total_skipped += int(resp["skipped_count"])
        if total_batches > 1:
            print(
                f"  [batch {batch_num}/{total_batches}] "
                f"created={resp['created_count']} updated={resp['updated_count']} skipped={resp['skipped_count']}"
            )

    print(
        f"Push complete ({len(items)} total): created={total_created}, "
        f"updated={total_updated}, skipped={total_skipped} "
        f"(redacted={sum(redactions.values())} secret matches)"
    )
    return 0


def _cmd_import_file(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    host_id = args.host_id or cfg.host_id
    project_path = Path(args.project).expanduser() if args.project else Path.cwd()

    scanned = load_generic_file(args.file, agent=args.agent, title_override=args.title)
    items: list[SessionPushItem] = []
    redactions: Counter[str] = Counter()
    for sess in scanned:
        if args.branch:
            sess.branch = args.branch
        if args.parent:
            sess.parent_refs = [p.strip() for p in args.parent.split(",") if p.strip()]
        item = scanned_to_push_item(
            sess,
            host_id=host_id,
            project_override=project_path,
            include_dirty_patch=args.include_dirty,
        )
        cleaned, counts = redact_session_item(item)
        redactions.update(counts)
        items.append(cleaned)

    if args.dry_run:
        print(f"[dry-run] Parsed {len(items)} session(s) from {args.file}, redactions={dict(redactions)}")
        for it in items:
            print(f"  - {it.project_name} | {it.agent} | {it.title} ({len(it.transcript)} turns)")
        return 0

    client = HubClient(cfg, local_db=args.local_db)
    resp = client.push_batch(SessionPushBatchRequest(sessions=items, infer_git_edges=True))
    print(
        f"Imported {len(items)} session(s): created={resp['created_count']}, "
        f"updated={resp['updated_count']}, skipped={resp['skipped_count']}"
    )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    client = HubClient(cfg, local_db=args.local_db)
    candidates = _resolve_project_candidates(args.project)
    last_exc: Exception | None = None
    st: ProjectStatusResponse | None = None
    for pid in candidates:
        try:
            st = client.get_status(pid, limit=args.limit)
            break
        except Exception as exc:
            last_exc = exc
    if st is None:
        assert last_exc is not None
        raise last_exc

    hosts_str = " · ".join(
        f"{h.host_id} ({'online' if h.online else 'offline'})" for h in st.hosts
    )
    print(f"Repository : {st.project.name} ({st.project.project_id})")
    print(f"Hosts      : {hosts_str or 'none'}")
    print(f"Branches   : {', '.join(st.active_branches) or 'none'} ({st.project.node_count} nodes total)")
    if st.dirty_nodes:
        print(f"Dirty Patch: {len(st.dirty_nodes)} node(s) carry uncommitted patches:")
        for dn in st.dirty_nodes[:5]:
            print(f"  ● [{dn.short_label}] {dn.host_id} · {dn.agent} · {dn.branch} — {dn.title}")
    if st.recent_nodes:
        print("Recent     :")
        for rn in st.recent_nodes:
            ts = rn.ended_at[:16].replace("T", " ")
            print(f"  - [{rn.short_label}] {ts} | {rn.host_id} · {rn.agent} | {rn.branch} | {rn.title}")
    return 0


def _cmd_tree(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    client = HubClient(cfg, local_db=args.local_db)
    candidates = _resolve_project_candidates(args.project)
    last_exc: Exception | None = None
    g: ProjectGraphResponse | None = None
    for pid in candidates:
        try:
            g = client.get_graph(pid)
            break
        except Exception as exc:
            last_exc = exc
    if g is None:
        assert last_exc is not None
        raise last_exc

    hosts_by_id = {h.host_id: h for h in g.hosts}
    hosts_bar = " · ".join(
        f"{h.host_id} ({'online' if h.online else 'offline'})" for h in g.hosts
    )
    print(f"仓库: {g.project.name}   [Hosts: {hosts_bar}]")
    print("")
    for n in g.nodes:
        indent = "  " * n.lane
        prefix = "🔀" if n.is_merge else ("├─●" if n.lane > 0 else "●")
        host_online = hosts_by_id.get(n.host_id).online if n.host_id in hosts_by_id else False
        h_dot = "●" if host_online else "○"
        ref = "dirty patch attached" if n.has_dirty_patch else (f"code@{n.end_commit[:7]}" if n.end_commit else "")
        ref_str = f" ({ref})" if ref else ""
        print(f"{indent}{prefix} {n.branch} ── [{n.short_label}] {h_dot} {n.host_id} · {n.agent} · {n.title}{ref_str}")
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    client = HubClient(cfg, local_db=args.local_db)
    resolved_project = _resolve_project_arg(args.project) if args.project else None
    hits = client.search(
        query=args.query,
        project_id=resolved_project,
        host_id=args.host,
        agent=args.agent,
        limit=args.limit,
    )
    if not hits:
        print("No matching sessions found.")
        return 0
    for h in hits:
        state_lbl = "online" if h.host_online else "offline"
        print(f"[{h.short_label}] {h.project_name} | {h.host_id} ({state_lbl}) · {h.agent} | {h.title}")
        print(f"  id={h.node_id}  branch={h.branch}  ended={h.ended_at[:16]}")
        if h.snippet:
            print(f"  {h.snippet}")
    return 0


def _cmd_edit(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    if (
        args.title is None
        and args.summary is None
        and args.status is None
        and args.branch is None
        and args.todo is None
    ):
        raise ValueError("Provide at least one field to update (--title, --summary, --status, --branch, --todo).")
    client = HubClient(cfg, local_db=args.local_db)
    updated = client.update_node(
        args.node,
        UpdateNodeRequest(
            title=args.title,
            handoff_summary=args.summary,
            status=args.status,
            branch=args.branch,
            todos=args.todo,
        ),
    )
    print(f"Updated [{updated['short_label']}] ({updated['node_id']}): {updated['title']} [{updated['status']}]")
    return 0


def _cmd_merge(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    client = HubClient(cfg, local_db=args.local_db)
    pid = _resolve_project_arg(args.project)
    parents = [p.strip() for p in args.parents.split(",") if p.strip()]
    detail = client.merge(
        MergeNodeRequest(
            project_id=pid,
            parent_ids=parents,
            host_id=args.host_id or cfg.host_id,
            agent=args.agent,
            branch=args.branch,
            title=args.title,
            handoff_summary=args.summary or "",
        )
    )
    print(f"Created merge node [{detail['short_label']}] ({detail['node_id']}) -> {detail['branch']}")
    return 0


def _cmd_link(args: argparse.Namespace) -> int:
    target = Path(args.path or ".").expanduser().resolve()
    anchor = write_project_anchor(target, project_id=args.project_id, name=args.name)
    print(f"Created .agenthub-project in {anchor.local_path}")
    print(f"  project_id : {anchor.project_id}")
    print(f"  name       : {anchor.name}")
    return 0


def _cmd_bind(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    local_path = str(Path(args.path or ".").expanduser().resolve())
    host_id = args.host_id or cfg.host_id
    client = HubClient(cfg, local_db=args.local_db)
    res = client.bind_path(
        BindProjectPathRequest(
            host_id=host_id,
            local_path=local_path,
            target_project_id=args.to,
            target_project_name=args.name,
            source_project_id=args.source_project,
        )
    )
    print(f"Bound {res['host_id']}:{res['local_path']} -> {res['target_project_id']}")
    return 0


def _cmd_merge_projects(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    client = HubClient(cfg, local_db=args.local_db)
    res = client.merge_projects(
        MergeProjectsRequest(
            source_project_id=args.source,
            target_project_id=args.into,
        )
    )
    print(
        f"Merged '{res['source_project_id']}' into '{res['target_project_name']}' ({res['target_project_id']}): "
        f"moved_nodes={res['moved_nodes']}, bindings_created={res['bindings_created']}"
    )
    return 0


def _cmd_delete_node(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    client = HubClient(cfg, local_db=args.local_db)
    res = client.delete_node(args.node)
    print(
        f"Deleted node [{res['short_label']}] ({res['node_id']}) from {res['project_id']} "
        f"(blobs_removed={res.get('blobs_removed', 0)})"
    )
    return 0


def _cmd_delete_project(args: argparse.Namespace) -> int:
    if not args.yes:
        raise ValueError("Refusing to delete project without --yes confirmation.")
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    client = HubClient(cfg, local_db=args.local_db)
    res = client.delete_project(args.project)
    print(
        f"Deleted project '{res['name']}' ({res['project_id']}): "
        f"deleted_nodes={res['deleted_nodes']}, blobs_removed={res.get('blobs_removed', 0)}"
    )
    return 0


def _cmd_heartbeat(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    client = HubClient(cfg, local_db=args.local_db)
    res = client.heartbeat(
        HostHeartbeatRequest(
            host_id=args.host_id or cfg.host_id,
            hostname=default_host_id(),
            os=default_os_label(),
        )
    )
    print(f"Heartbeat OK: host={res['host_id']} online={res['online']} last_seen={res['last_seen_at']}")
    return 0


_BACKUP_SUBCOMMANDS = frozenset({"now", "status", "restore", "keygen", "schedule", "export"})


def _ensure_backup_stderr_logger() -> logging.Logger:
    """Attach a raw JSON-line stderr handler to ``agenthub.backup`` once."""
    from agenthub.backup.runner import BACKUP_LOGGER_NAME

    logger = logging.getLogger(BACKUP_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    if not any(getattr(h, "_aghub_backup_stderr", False) for h in logger.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler._aghub_backup_stderr = True  # type: ignore[attr-defined]
        logger.addHandler(handler)
    return logger


def _normalize_backup_argv(argv: list[str]) -> list[str]:
    """Preserve legacy `aghub backup <dest.tar.gz|.db>` positional syntax."""
    if len(argv) < 2 or argv[0] != "backup":
        return argv
    rest = argv[1:]
    idx = 0
    while idx < len(rest):
        token = rest[idx]
        if token in ("-h", "--help"):
            return argv
        if token == "--data-dir":
            idx += 2
            continue
        if token.startswith("--data-dir="):
            idx += 1
            continue
        if token.startswith("-"):
            return argv
        if token in _BACKUP_SUBCOMMANDS:
            return argv
        return ["backup", "export", *rest]
    return argv


def _cmd_backup_export(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    data_dir = Path(args.data_dir).expanduser() if args.data_dir else cfg.data_dir
    store = SQLiteStore(data_dir)
    dest_str = str(args.dest)
    if dest_str.endswith((".tar.gz", ".tgz")):
        out = store.export_full_backup(args.dest)
        print(f"Full consistent backup (SQLite + blobs) written to {out}")
    else:
        out = store.export_sqlite_backup(args.dest)
        print(f"SQLite backup written to {out}")
        print(
            "Note: `.db` backup only contains metadata/index; use a `.tar.gz` destination to include `blobs/`.",
            file=sys.stderr,
        )
    return 0


def _cmd_backup_now(args: argparse.Namespace) -> int:
    from agenthub.backup.config import BackupConfig
    from agenthub.backup.runner import run_backup

    logger = _ensure_backup_stderr_logger()
    cfg = BackupConfig.from_env(data_dir=args.data_dir)
    if args.if_enabled and not cfg.enabled:
        if args.json:
            print(json.dumps({"status": "skipped", "reason": "AGENTHUB_BACKUP_ENABLED is false"}))
        return 0

    result = run_backup(cfg, dry_run=args.dry_run, logger=logger)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
        return 0

    if result.dry_run:
        print(
            f"[dry-run] Backup snapshot verified: {result.file_name} "
            f"(raw={result.snapshot_bytes}B, compressed={result.compressed_bytes}B, "
            f"artifact={result.uploaded_bytes}B, blobs={result.blob_count}, "
            f"encrypted={result.encrypted}, md5={result.md5_checksum})"
        )
        return 0

    print(
        f"Backup succeeded: {result.remote_folder}/{result.file_name} "
        f"(file_id={result.file_id}, bytes={result.uploaded_bytes}, "
        f"blobs={result.blob_count}, md5={result.md5_checksum}, "
        f"verified={result.verified})"
    )
    if result.retention_deleted or result.retention_failed:
        print(
            f"Retention: deleted={result.retention_deleted}, "
            f"failed={result.retention_failed}"
        )
    return 0


def _cmd_backup_status(args: argparse.Namespace) -> int:
    from agenthub.backup.config import BackupConfig
    from agenthub.backup.state import load_backup_state

    cfg = BackupConfig.from_env(data_dir=args.data_dir)
    state = load_backup_state(cfg.state_path)
    if args.json:
        payload = state.model_dump()
        payload["enabled"] = cfg.enabled
        payload["schedule"] = cfg.schedule
        payload["state_path"] = str(cfg.state_path)
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"Backup Status  : {state.last_status}")
    print(f"Enabled        : {cfg.enabled} (schedule={cfg.schedule}, retention={cfg.retention_days}d)")
    print(f"State File     : {cfg.state_path}")
    print(f"Last Success   : {state.last_success_at or 'never'}")
    if state.last_finished_at:
        print(f"Last Run       : {state.last_started_at} -> {state.last_finished_at}")
    if state.last_file_id:
        folder_prefix = f"{state.last_remote_folder}/" if state.last_remote_folder else ""
        print(f"Last File      : {folder_prefix}{state.last_file_name} (id={state.last_file_id})")
        print(
            f"Last Size/MD5  : {state.last_uploaded_bytes} bytes "
            f"(snapshot={state.last_snapshot_bytes} bytes, md5={state.last_md5}, "
            f"verified={state.last_verified})"
        )
    if state.last_error:
        print(f"Last Error     : [{state.last_error_code or 'ERROR'}] {state.last_error}")
    if state.pending_cleanup_dirs:
        print(f"Preserved Tmp  : {len(state.pending_cleanup_dirs)} failed run dir(s) kept for debugging")
    return 0


def _cmd_backup_restore(args: argparse.Namespace) -> int:
    from agenthub.backup.config import BackupConfig
    from agenthub.backup.runner import restore_backup

    logger = _ensure_backup_stderr_logger()
    cfg = BackupConfig.from_env(data_dir=args.data_dir)
    out_path = Path(args.out).expanduser() if args.out else None
    key_file = Path(args.key_file).expanduser() if args.key_file else None
    result = restore_backup(
        cfg,
        target_date=args.date,
        output_path=out_path,
        private_key_path=key_file,
        logger=logger,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
        return 0

    print(f"Restored snapshot: {result.file_name} (file_id={result.file_id})")
    print(f"  output   : {result.output_path}")
    print(f"  sqlite   : {result.db_path} (PRAGMA integrity_check: ok)")
    print(f"  blobs    : {result.blob_count} file(s)")
    print(f"  md5      : {result.md5_checksum} ({result.downloaded_bytes} bytes)")
    print(
        "Next step: inspect the restored files first. Before replacing the live "
        "server data directory, stop `agenthub.service` first."
    )
    return 0


def _cmd_backup_keygen(args: argparse.Namespace) -> int:
    from agenthub.backup.crypto import generate_keypair, write_private_key_file

    keypair = generate_keypair()
    if args.out_private:
        saved = write_private_key_file(
            Path(args.out_private),
            keypair,
            force=args.force,
        )
        print(f"Saved private key (chmod 600): {saved}")
        print(f"AGENTHUB_BACKUP_PUBLIC_KEY={keypair.public_key}")
        print(
            "IMPORTANT: Keep the private key offline on your local machine. "
            "Never upload it to Google Drive or commit it to Git."
        )
        return 0

    print(f"AGENTHUB_BACKUP_PUBLIC_KEY={keypair.public_key}")
    print(f"AGENTHUB_BACKUP_PRIVATE_KEY={keypair.private_key}")
    print(
        "IMPORTANT: Put ONLY AGENTHUB_BACKUP_PUBLIC_KEY on the server. "
        "Store the private key offline; losing it makes backups unrecoverable.",
        file=sys.stderr,
    )
    return 0


def _cmd_backup_schedule(args: argparse.Namespace) -> int:
    from agenthub.backup.config import BackupConfig
    from agenthub.backup.scheduler import (
        render_cron_entry,
        render_systemd_service,
        render_systemd_timer,
    )

    cfg = BackupConfig.from_env(data_dir=args.data_dir)
    schedule = args.schedule or cfg.schedule
    if args.format == "cron":
        print(
            render_cron_entry(
                schedule=schedule,
                remote_base=args.remote_base,
                data_dir=args.data_dir,
            )
        )
        return 0

    print("# /etc/systemd/system/agenthub-backup.service")
    print(
        render_systemd_service(
            remote_base=args.remote_base,
            service_user=args.user or "",
            data_dir=args.data_dir,
        )
    )
    print("# /etc/systemd/system/agenthub-backup.timer")
    print(render_systemd_timer(schedule=schedule))
    return 0


def _cmd_demo_seed(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    client = HubClient(cfg, local_db=args.local_db)
    g = client.seed_demo()
    print(f"Seeded demo project '{g.project.name}' ({g.project.project_id}) with {len(g.nodes)} nodes.")
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    from agenthub.mcp.server import run_mcp_stdio

    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    if args.data_dir:
        cfg.data_dir = Path(args.data_dir).expanduser()
    run_mcp_stdio(cfg, local_db=args.local_db)
    return 0


def _cmd_push_one(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    if args.data_dir:
        cfg.data_dir = Path(args.data_dir).expanduser()

    client = HubClient(cfg, local_db=args.local_db, timeout=float(args.timeout))
    res = sync_single_session(
        cfg,
        client.push_batch,
        session_id=args.session,
        agent=args.agent,
        transcript_path=args.transcript,
        cwd=args.cwd,
        project_override=Path(args.project).expanduser() if args.project else None,
        host_id=args.host_id,
        include_dirty=args.include_dirty,
        infer_git_edges=not args.no_infer_edges,
        queue_on_error=args.queue_on_error,
        flush_queued=not args.no_flush_outbox,
        debounce_seconds=float(args.debounce),
    )

    if args.json:
        print(json.dumps(res.to_dict(), ensure_ascii=False))
        return 0

    if not args.quiet:
        if res.status == "pushed":
            action = "created" if res.created else ("updated" if res.updated else "skipped")
            extra = f", outbox_flushed={res.outbox_flushed}" if res.outbox_flushed else ""
            print(
                f"Push-one {action}: [{res.short_label or '-'}] {res.project_id} "
                f"(redacted={res.redaction_count}{extra})"
            )
        elif res.status == "queued":
            print(
                f"Server unreachable; queued redacted session in outbox "
                f"(pending={res.outbox_remaining})."
            )
        elif res.status == "rejected":
            print(f"Push-one rejected by server: {res.error}", file=sys.stderr)
        else:
            print(f"Push-one {res.status}.")
    return 0


def _cmd_flush_outbox(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    if args.data_dir:
        cfg.data_dir = Path(args.data_dir).expanduser()

    outbox_dir = get_outbox_dir(cfg.data_dir)
    pending = count_outbox(outbox_dir)
    if args.dry_run:
        print(f"Outbox directory: {outbox_dir} ({pending} pending session(s))")
        return 0
    if pending == 0:
        print("Outbox is empty.")
        return 0

    client = HubClient(cfg, local_db=args.local_db, timeout=float(args.timeout))
    flushed, remaining = flush_outbox(outbox_dir, client.push_batch, batch_size=args.batch_size)
    print(f"Flushed {flushed} queued session(s); remaining={remaining}.")
    return 0 if remaining == 0 else 1


def _cmd_sync_background(args: argparse.Namespace) -> int:
    """Fail-open periodic sync across all local agent adapters + offline outbox."""
    cfg = load_client_config()
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    if args.token:
        cfg.token = args.token
    if args.data_dir:
        cfg.data_dir = Path(args.data_dir).expanduser()

    client = HubClient(cfg, local_db=args.local_db, timeout=float(args.timeout))
    if not args.local_db:
        try:
            client._request("GET", "/api/health")
        except Exception:
            # Server/tunnel offline: fail open quietly without burning CPU
            return 0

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

    outbox_dir = get_outbox_dir(cfg.data_dir)
    flushed = 0
    if count_outbox(outbox_dir) > 0:
        flushed, _ = flush_outbox(outbox_dir, client.push_batch)

    agents = [a.strip() for a in args.agents.split(",") if a.strip()]
    items, _ = _scan_and_redact(
        agents=agents,
        host_id=cfg.host_id,
        project_path=None,
        limit=args.limit,
        include_dirty=False,
    )
    items = [it for it in items if not is_path_excluded(it.local_path, cfg.exclude_paths)]
    items.sort(key=lambda s: (s.started_at or s.ended_at or "", s.source_session_id))

    created = updated = skipped = 0
    for idx in range(0, len(items), 20):
        chunk = items[idx : idx + 20]
        try:
            resp = client.push_batch(SessionPushBatchRequest(sessions=chunk, infer_git_edges=True))
            created += int(resp.get("created_count", 0))
            updated += int(resp.get("updated_count", 0))
            skipped += int(resp.get("skipped_count", 0))
        except Exception:
            break

    if not args.quiet:
        print(
            f"Background sync complete: created={created}, updated={updated}, "
            f"skipped={skipped}, outbox_flushed={flushed}"
        )
    return 0


def _cmd_hook(args: argparse.Namespace) -> int:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    try:
        cfg = load_client_config()
        if args.data_dir:
            cfg.data_dir = Path(args.data_dir).expanduser()
        if args.event == "session-start":
            out = handle_session_start_hook(
                payload,
                cfg,
                HubClient,
                agent=args.agent,
                local_db=args.local_db,
                timeout=float(args.timeout),
            )
        else:
            out = handle_stop_hook(
                payload,
                cfg,
                agent=args.agent,
                local_db=args.local_db,
                debounce_seconds=float(args.debounce),
            )
    except Exception:
        out = {}

    print(json.dumps(out, ensure_ascii=False))
    return 0


def _cmd_plugin(args: argparse.Namespace) -> int:
    home_dir = Path(args.home_dir).expanduser() if getattr(args, "home_dir", None) else None

    if args.plugin_action == "install":
        target = args.target
        if target == "all":
            res = install_all_plugins(
                home_dir=home_dir,
                load_service=not args.no_load,
                interval_seconds=args.interval,
            )
            print(f"Detected agents: {', '.join(res['detected']) or 'none'}")
            for name, detail in res["installed"].items():
                print(f"  ✓ {name}: {detail}")
            return 0
        if target == "antigravity":
            target_dir = Path(args.target_dir).expanduser() if args.target_dir else None
            installed = install_antigravity_plugin(target_dir=target_dir, home_dir=home_dir)
            print(f"Installed Antigravity plugin to {installed}")
            return 0
        if target == "claude-code":
            res = install_claude_code_plugin(home_dir=home_dir)
            print(f"Installed Claude Code plugin: {res['plugin_dir']} (MCP + Hooks + Skill)")
            return 0
        if target == "codex":
            res = install_codex_plugin(home_dir=home_dir)
            print(f"Installed Codex integration: {res['config_toml']} (MCP + Skill, existing notify preserved)")
            return 0
        if target == "dsh":
            res = install_dsh_plugin(home_dir=home_dir)
            print(f"Installed DSH integration: {res['mcp_script']} + shared skill")
            return 0
        if target == "copilot":
            res = install_copilot_plugin(home_dir=home_dir)
            print(f"Installed GitHub Copilot integration: {res['mcp_script']} + skill")
            return 0
        if target == "sync-daemon":
            res = install_sync_daemon(
                home_dir=home_dir,
                interval_seconds=args.interval,
                load_service=not args.no_load,
            )
            print(f"Installed sync-daemon ({res['platform']}): {res['service_file']} (loaded={res['loaded']})")
            return 0
        if target == "ssh-tunnel":
            res = install_ssh_tunnel_daemon(
                home_dir=home_dir,
                load_service=not args.no_load,
            )
            print(f"Installed ssh-tunnel daemon ({res['platform']}): {res['service_file']} (loaded={res['loaded']})")
            return 0
        raise ValueError(f"Unsupported plugin target: {target}")

    if args.plugin_action == "uninstall":
        target = args.target
        if target == "all":
            res = uninstall_all_plugins(home_dir=home_dir, unload_service=not args.no_load)
            for name, removed in res.items():
                print(f"  {'✓ removed' if removed else '- skipped'}: {name}")
            return 0
        if target == "antigravity":
            target_dir = Path(args.target_dir).expanduser() if args.target_dir else None
            removed = uninstall_antigravity_plugin(target_dir=target_dir, home_dir=home_dir)
        elif target == "claude-code":
            removed = uninstall_claude_code_plugin(home_dir=home_dir)
        elif target == "codex":
            removed = uninstall_codex_plugin(home_dir=home_dir)
        elif target == "dsh":
            removed = uninstall_dsh_plugin(home_dir=home_dir)
        elif target == "copilot":
            removed = uninstall_copilot_plugin(home_dir=home_dir)
        elif target == "sync-daemon":
            removed = uninstall_sync_daemon(home_dir=home_dir, unload_service=not args.no_load)
        elif target == "ssh-tunnel":
            removed = uninstall_ssh_tunnel_daemon(home_dir=home_dir, unload_service=not args.no_load)
        else:
            raise ValueError(f"Unsupported plugin target: {target}")
        print(f"{'Uninstalled' if removed else 'Not installed'}: {target}")
        return 0

    if args.plugin_action == "doctor":
        cfg = load_client_config()
        if args.server:
            cfg.server_url = args.server.rstrip("/")
        if args.token:
            cfg.token = args.token
        pdir = Path(args.plugin_dir).expanduser() if args.plugin_dir else None
        report = collect_plugin_doctor(
            cfg, HubClient, plugin_dir=pdir, home_dir=home_dir, local_db=args.local_db
        )
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0
        print(f"Config        : {report['config_path']} ({'found' if report['config_exists'] else 'missing'})")
        print(f"Server URL    : {report['server_url']} (host_id={report['host_id']}, token={'set' if report['token_configured'] else 'empty'})")
        tun_rep = report.get("ssh_tunnel") or {}
        if tun_rep.get("configured"):
            t_state = "OPEN" if tun_rep.get("local_port_open") else "CLOSED"
            pid_note = f", pid={tun_rep['tracked_pid']}" if tun_rep.get("tracked_pid") else ""
            daemon_note = "installed" if tun_rep.get("daemon_installed") else "on-demand"
            print(
                f"SSH Tunnel    : {t_state} ({tun_rep['target']} -> {tun_rep['remote_endpoint']}, "
                f"auto={tun_rep['auto_tunnel']}, mode={daemon_note}{pid_note})"
            )
        else:
            print("SSH Tunnel    : not configured")
        if report["server_reachable"]:
            h = report["server_health"] or {}
            stats = h.get("stats") or {}
            print(f"Server Health : OK ({stats or h})")
        else:
            print(f"Server Health : UNREACHABLE — {report['server_error']}")
        print(f"Outbox Queue  : {report['outbox_pending']} pending session(s)")
        integ = report["integrations"]
        ag = integ["antigravity"]
        cc = integ["claude-code"]
        cx = integ["codex"]
        ds = integ["dsh"]
        cp = integ.get("copilot", {"installed": False, "mcp_wrapper": False, "skill": False})
        sd = integ["sync-daemon"]
        st_d = integ.get("ssh-tunnel", {"installed": False, "service_file": ""})
        print(f"Antigravity   : {'installed' if ag['installed'] else 'not installed'} ({ag['dir']})")
        print(f"Claude Code   : {'installed' if cc['installed'] else 'partial/missing'} (mcp={cc['mcp']}, hooks={cc['hooks']}, skill={cc['skill']})")
        print(f"Codex CLI     : {'installed' if cx['installed'] else 'partial/missing'} (mcp={cx['mcp']}, skill={cx['skill']})")
        print(f"DeepSeek DSH  : {'installed' if ds['installed'] else 'partial/missing'} (wrapper={ds['mcp_wrapper']}, shared_skill={ds['shared_skill']})")
        print(f"GH Copilot    : {'installed' if cp['installed'] else 'partial/missing'} (wrapper={cp['mcp_wrapper']}, skill={cp['skill']})")
        print(f"Sync Daemon   : {'installed' if sd['installed'] else 'not installed'} ({sd['service_file']})")
        if st_d["installed"] or tun_rep.get("configured"):
            print(f"Tunnel Daemon : {'installed' if st_d['installed'] else 'not installed'} ({st_d['service_file']})")
        return 0

    raise ValueError(f"Unknown plugin action: {args.plugin_action}")


def _cmd_tunnel(args: argparse.Namespace) -> int:
    cfg = load_client_config()
    if getattr(args, "server", None):
        cfg.server_url = args.server.rstrip("/")
    if getattr(args, "ssh", None):
        cfg.ssh_target = args.ssh.strip()
    if getattr(args, "ssh_port", None) is not None:
        cfg.ssh_port = args.ssh_port if args.ssh_port > 0 else None
    if getattr(args, "ssh_remote_port", None) is not None:
        cfg.ssh_remote_port = args.ssh_remote_port

    action = args.tunnel_action or "status"

    if action == "run":
        return run_ssh_tunnel_foreground(cfg)

    if action == "down":
        stopped = stop_ssh_tunnel(cfg)
        if not getattr(args, "quiet", False):
            print("Stopped AgentHub SSH tunnel." if stopped else "No tracked AgentHub SSH tunnel is running.")
        return 0

    if action == "up":
        if not cfg.ssh_target.strip():
            raise RuntimeError("SSH tunnel is not configured. Run `aghub init --ssh user@your-server` first.")
        status = ensure_ssh_tunnel(cfg, connect_timeout=float(args.timeout))
        if getattr(args, "json", False):
            print(json.dumps(status.to_dict(), indent=2, ensure_ascii=False))
            return 0 if status.ok else 1
        if not status.ok:
            raise RuntimeError(f"Failed to establish SSH tunnel to {cfg.ssh_target}: {status.error}")
        if not args.quiet:
            verb = "Started" if status.started else "Verified active"
            pid_part = f" (pid={status.pid})" if status.pid else ""
            print(
                f"{verb} SSH tunnel: {status.local_host}:{status.local_port} -> "
                f"{status.target} ({status.remote_host}:{status.remote_port}){pid_part}"
            )
        return 0

    if action == "status":
        info = inspect_ssh_tunnel(cfg)
        if getattr(args, "json", False):
            print(json.dumps(info, indent=2, ensure_ascii=False))
            return 0
        if not info["configured"]:
            print("SSH Tunnel : not configured (set with `aghub init --ssh user@your-server`)")
            return 0
        state = "OPEN" if info["local_port_open"] else "CLOSED"
        print(f"SSH Tunnel : {state}")
        print(f"  target   : {info['target']}" + (f" (port {info['ssh_port']})" if info["ssh_port"] else ""))
        print(f"  forward  : {info['local_endpoint']} -> {info['remote_endpoint']}")
        print(f"  auto     : {info['auto_tunnel']}")
        if info["tracked_pid"]:
            print(f"  pid      : {info['tracked_pid']}")
        if info["last_log"]:
            print(f"  last_log : {info['last_log']}")
        return 0

    raise ValueError(f"Unknown tunnel action: {action}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aghub",
        description="AgentHub — GitHub-style cross-host, multi-agent session tree hub.",
    )
    parser.add_argument("--version", action="version", version=f"agenthub {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_conn_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--server", default=None, help=f"Server URL (default from config or {DEFAULT_SERVER_URL})")
        p.add_argument("--token", default=None, help="Bearer token")
        p.add_argument("--local-db", action="store_true", help="Operate directly on local SQLite store instead of HTTP API")

    # serve
    p_serve = sub.add_parser("serve", help="Run the AgentHub FastAPI server and Web UI")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    p_serve.add_argument("--data-dir", default=None, help=f"Data directory (default: {DEFAULT_DATA_DIR})")
    p_serve.add_argument("--token", default=None, help="Bearer token (or set AGENTHUB_TOKEN)")
    p_serve.add_argument("--init-token", action="store_true", help="Generate a random Bearer token on startup if unset")
    p_serve.add_argument("--online-window", type=int, default=300, help="Host online window in seconds")
    p_serve.add_argument("--seed-demo", action="store_true", help="Seed the paper_draft demo repository on startup")
    p_serve.add_argument("--log-level", default="info")
    p_serve.set_defaults(func=_cmd_serve)

    # init
    p_init = sub.add_parser("init", help="Save client configuration (~/.config/agenthub/config.toml)")
    p_init.add_argument("--server", default=None, help="Server URL")
    p_init.add_argument("--token", default=None, help="Bearer token")
    p_init.add_argument("--generate-token", action="store_true", help="Generate a new random token")
    p_init.add_argument("--host-id", default=None, help="Host display ID (e.g., MacBook, Lab-4090)")
    p_init.add_argument("--data-dir", default=None, help="Local SQLite data directory")
    p_init.add_argument(
        "--exclude-path",
        action="append",
        default=None,
        help="Directory prefix excluded from automatic hook sync (repeat flag for multiple)",
    )
    p_init.add_argument(
        "--ssh",
        default=None,
        help="SSH target (e.g., user@your-server or ~/.ssh/config Host alias) for automatic SSH tunnel",
    )
    p_init.add_argument("--no-ssh", action="store_true", help="Clear configured SSH tunnel target")
    p_init.add_argument("--ssh-port", type=int, default=None, help="Optional SSH port (omit to use default / ~/.ssh/config)")
    p_init.add_argument("--ssh-remote-host", default=None, help="Remote bind host on SSH server (default: 127.0.0.1)")
    p_init.add_argument("--ssh-remote-port", type=int, default=None, help="Remote AgentHub port on SSH server (default: 8765)")
    p_init.add_argument("--ssh-identity", default=None, help="Optional SSH private key path (-i)")
    p_init.add_argument(
        "--auto-tunnel",
        dest="auto_tunnel",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable automatic on-demand SSH tunnel connection (default: enabled)",
    )
    p_init.set_defaults(func=_cmd_init)

    # scan
    p_scan = sub.add_parser("scan", help="Read-only local scan of agent histories with redaction preview")
    p_scan.add_argument("--agents", default="antigravity,codex,claude-code,dsh,copilot", help="Comma-separated adapters")
    p_scan.add_argument("--project", default=None, help="Filter or anchor to a specific project path")
    p_scan.add_argument("--host-id", default=None, help="Override host ID")
    p_scan.add_argument("--limit", type=int, default=50, help="Max sessions per agent (0 for unlimited)")
    p_scan.add_argument("--all", action="store_true", help="Scan all sessions across all adapters without limit")
    p_scan.add_argument("--json", action="store_true", help="Emit JSON output")
    p_scan.set_defaults(func=_cmd_scan)

    # push
    p_push = sub.add_parser("push", help="Scan, redact client-side, and idempotently push sessions")
    _add_conn_flags(p_push)
    p_push.add_argument("--agents", default="antigravity,codex,claude-code,dsh,copilot", help="Comma-separated adapters")
    p_push.add_argument("--project", default=None, help="Filter or anchor to a specific project path")
    p_push.add_argument("--host-id", default=None, help="Override host ID")
    p_push.add_argument("--limit", type=int, default=50, help="Max sessions per agent (0 for unlimited)")
    p_push.add_argument("--all", action="store_true", help="Push all historical sessions without limit")
    p_push.add_argument("--batch-size", type=int, default=20, help="Sessions per HTTP upload batch (default: 20)")
    p_push.add_argument("--include-dirty", action="store_true", help="Attach uncommitted git diff as dirty patch")
    p_push.add_argument("--no-infer-edges", action="store_true", help="Disable automatic Git-timeline edge inference")
    p_push.add_argument("--dry-run", action="store_true", help="Preview without uploading")
    p_push.set_defaults(func=_cmd_push)

    # import-file
    p_imp = sub.add_parser("import-file", help="Import a Markdown / JSON / JSONL transcript (e.g., DeepSeek)")
    _add_conn_flags(p_imp)
    p_imp.add_argument("file", help="Path to .md, .json, or .jsonl transcript file")
    p_imp.add_argument("--project", default=None, help="Project folder path (default: cwd)")
    p_imp.add_argument("--agent", default="deepseek", help="Agent label (default: deepseek)")
    p_imp.add_argument("--branch", default=None, help="Branch name")
    p_imp.add_argument("--parent", default=None, help="Comma-separated parent node IDs or short labels")
    p_imp.add_argument("--title", default=None, help="Custom session title")
    p_imp.add_argument("--host-id", default=None, help="Override host ID")
    p_imp.add_argument("--include-dirty", action="store_true", help="Attach current repo dirty patch")
    p_imp.add_argument("--dry-run", action="store_true", help="Preview without uploading")
    p_imp.set_defaults(func=_cmd_import_file)

    # status
    p_st = sub.add_parser("status", help="Show concise cross-host status for the current folder or project")
    _add_conn_flags(p_st)
    p_st.add_argument("project", nargs="?", default=None, help="Project folder path or project_id (default: cwd)")
    p_st.add_argument("--limit", type=int, default=5)
    p_st.set_defaults(func=_cmd_status)

    # tree
    p_tree = sub.add_parser("tree", help="Print GitHub-style ASCII session tree for a project")
    _add_conn_flags(p_tree)
    p_tree.add_argument("project", nargs="?", default=None, help="Project folder path or project_id (default: cwd)")
    p_tree.set_defaults(func=_cmd_tree)

    # search
    p_search = sub.add_parser("search", help="Full-text search across synced sessions (including offline hosts)")
    _add_conn_flags(p_search)
    p_search.add_argument("query", help="Search keywords")
    p_search.add_argument("--project", default=None)
    p_search.add_argument("--host", default=None)
    p_search.add_argument("--agent", default=None)
    p_search.add_argument("--limit", type=int, default=20)
    p_search.set_defaults(func=_cmd_search)

    # edit
    p_edit = sub.add_parser("edit", help="Edit a session node's title, summary, status, branch, or todos")
    _add_conn_flags(p_edit)
    p_edit.add_argument("node", help="Node ID or short label (e.g., S3 or node_...)")
    p_edit.add_argument("--title", default=None, help="Updated node title")
    p_edit.add_argument("--summary", default=None, help="Updated handoff summary")
    p_edit.add_argument(
        "--status",
        choices=["done", "running", "paused", "merged", "archived"],
        default=None,
        help="Updated node status",
    )
    p_edit.add_argument("--branch", default=None, help="Updated branch name")
    p_edit.add_argument("--todo", action="append", default=None, help="Todo item (repeat flag for multiple)")
    p_edit.set_defaults(func=_cmd_edit)

    # merge
    p_merge = sub.add_parser("merge", help="Create a Merge / Handoff node combining parent sessions")
    _add_conn_flags(p_merge)
    p_merge.add_argument("--project", default=None, help="Project path or project_id (default: cwd)")
    p_merge.add_argument("--parents", required=True, help="Comma-separated parent node IDs or short labels")
    p_merge.add_argument("--title", required=True, help="Merge node title")
    p_merge.add_argument("--branch", default="main", help="Target branch (default: main)")
    p_merge.add_argument("--agent", default="antigravity")
    p_merge.add_argument("--host-id", default=None)
    p_merge.add_argument("--summary", default=None)
    p_merge.set_defaults(func=_cmd_merge)

    # link
    p_link = sub.add_parser("link", help="Write a .agenthub-project anchor file into a non-Git folder")
    p_link.add_argument("path", nargs="?", default=".", help="Folder path (default: cwd)")
    p_link.add_argument("--project-id", default=None, help="Explicit shared project_id (e.g. anchor:my-notes)")
    p_link.add_argument("--name", default=None, help="Display name for the project tree")
    p_link.set_defaults(func=_cmd_link)

    # bind
    p_bind = sub.add_parser("bind", help="Bind a local folder path on this host to an existing cloud project")
    _add_conn_flags(p_bind)
    p_bind.add_argument("path", nargs="?", default=".", help="Local folder path (default: cwd)")
    p_bind.add_argument("--to", required=True, help="Target project_id or project name")
    p_bind.add_argument("--name", default=None, help="Project name if creating a new target project")
    p_bind.add_argument("--host-id", default=None, help="Override host ID")
    p_bind.add_argument("--source-project", default=None, help="Optional existing project_id to migrate")
    p_bind.set_defaults(func=_cmd_bind)

    # merge-projects
    p_mp = sub.add_parser("merge-projects", help="Merge two cloud projects into one unified tree (with persistent alias)")
    _add_conn_flags(p_mp)
    p_mp.add_argument("source", help="Source project_id or name to absorb")
    p_mp.add_argument("--into", required=True, help="Target project_id or name to keep")
    p_mp.set_defaults(func=_cmd_merge_projects)

    # delete-node
    p_dn = sub.add_parser("delete-node", help="Delete a specific session node and clean up orphan blobs")
    _add_conn_flags(p_dn)
    p_dn.add_argument("node", help="Node ID or short label (e.g., S3 or node_...)")
    p_dn.set_defaults(func=_cmd_delete_node)

    # delete-project
    p_dp = sub.add_parser("delete-project", help="Delete a project and all its session nodes")
    _add_conn_flags(p_dp)
    p_dp.add_argument("project", help="Project ID or name")
    p_dp.add_argument("--yes", "-y", action="store_true", help="Confirm permanent deletion")
    p_dp.set_defaults(func=_cmd_delete_project)

    # heartbeat
    p_hb = sub.add_parser("heartbeat", help="Mark current host as online on the hub")
    _add_conn_flags(p_hb)
    p_hb.add_argument("--host-id", default=None)
    p_hb.set_defaults(func=_cmd_heartbeat)

    # backup
    p_bk = sub.add_parser(
        "backup",
        help="Google Drive encrypted backup/restore (or local export: `aghub backup <file.tar.gz>`)",
    )
    bk_sub = p_bk.add_subparsers(dest="backup_action", required=True)

    p_bk_now = bk_sub.add_parser("now", help="Run a Google Drive backup immediately")
    p_bk_now.add_argument(
        "--dry-run",
        action="store_true",
        help="Create, compress, and encrypt snapshot locally without uploading to Drive",
    )
    p_bk_now.add_argument(
        "--if-enabled",
        action="store_true",
        help="Exit cleanly without backing up when AGENTHUB_BACKUP_ENABLED is false (for timers)",
    )
    p_bk_now.add_argument("--data-dir", default=None, help="Override AgentHub data directory")
    p_bk_now.add_argument("--json", action="store_true", help="Emit JSON summary")
    p_bk_now.set_defaults(func=_cmd_backup_now)

    p_bk_status = bk_sub.add_parser("status", help="Show latest backup status and metadata")
    p_bk_status.add_argument("--data-dir", default=None, help="Override AgentHub data directory")
    p_bk_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_bk_status.set_defaults(func=_cmd_backup_status)

    p_bk_restore = bk_sub.add_parser(
        "restore",
        help="Download, decrypt, and verify a Google Drive backup into a new local path",
    )
    p_bk_restore.add_argument("--date", required=True, help="Backup date to restore (YYYY-MM-DD)")
    p_bk_restore.add_argument(
        "--out",
        default=None,
        help="Target output directory (default: ./agenthub-restored-YYYYMMDD)",
    )
    p_bk_restore.add_argument(
        "--key-file",
        default=None,
        help="Path to local backup private key file (or set AGENTHUB_BACKUP_PRIVATE_KEY_PATH)",
    )
    p_bk_restore.add_argument("--data-dir", default=None, help="Override AgentHub data directory")
    p_bk_restore.add_argument("--json", action="store_true", help="Emit JSON summary")
    p_bk_restore.set_defaults(func=_cmd_backup_restore)

    p_bk_keygen = bk_sub.add_parser(
        "keygen",
        help="Generate an X25519 public/private keypair for backup encryption",
    )
    p_bk_keygen.add_argument(
        "--out-private",
        default=None,
        help="Write private key to this path with 0600 permissions instead of stdout",
    )
    p_bk_keygen.add_argument("--force", action="store_true", help="Overwrite existing private key file")
    p_bk_keygen.set_defaults(func=_cmd_backup_keygen)

    p_bk_sched = bk_sub.add_parser(
        "schedule",
        help="Print ready-to-install systemd timer/service units or crontab entry",
    )
    p_bk_sched.add_argument("--format", choices=["systemd", "cron"], default="systemd")
    p_bk_sched.add_argument("--schedule", default=None, help="Daily HH:MM time (default: from env or 03:00)")
    p_bk_sched.add_argument("--remote-base", default="/data/agenthub", help="Server base directory")
    p_bk_sched.add_argument("--user", default="", help="Optional systemd User/Group")
    p_bk_sched.add_argument("--data-dir", default=None, help="Optional data directory override")
    p_bk_sched.set_defaults(func=_cmd_backup_schedule)

    p_bk_exp = bk_sub.add_parser(
        "export",
        help="Create a local consistent backup (.tar.gz includes blobs/, .db is SQLite only)",
    )
    p_bk_exp.add_argument("dest", help="Destination .tar.gz (full) or .db (SQLite-only) path")
    p_bk_exp.add_argument("--data-dir", default=None)
    p_bk_exp.set_defaults(func=_cmd_backup_export)

    # demo-seed
    p_demo = sub.add_parser("demo-seed", help="Seed the paper_draft demo repository")
    _add_conn_flags(p_demo)
    p_demo.set_defaults(func=_cmd_demo_seed)

    # mcp
    p_mcp = sub.add_parser("mcp", help="Run the stdio MCP server for Antigravity / Codex / Claude Code")
    _add_conn_flags(p_mcp)
    p_mcp.add_argument("--data-dir", default=None)
    p_mcp.set_defaults(func=_cmd_mcp)

    # push-one
    p_po = sub.add_parser("push-one", help="Fast single-session incremental push with offline outbox fallback")
    _add_conn_flags(p_po)
    p_po.add_argument("--agent", default="antigravity", help="Agent adapter name (default: antigravity)")
    p_po.add_argument("--session", required=True, help="Source session / conversation ID")
    p_po.add_argument("--transcript", default=None, help="Direct path to transcript file")
    p_po.add_argument("--cwd", default=None, help="Workspace directory hint")
    p_po.add_argument("--project", default=None, help="Explicit project directory override")
    p_po.add_argument("--host-id", default=None, help="Override host ID")
    p_po.add_argument("--data-dir", default=None, help="Local data/outbox directory")
    p_po.add_argument("--include-dirty", action="store_true", help="Attach uncommitted git diff as dirty patch")
    p_po.add_argument("--no-infer-edges", action="store_true", help="Disable automatic Git-timeline edge inference")
    p_po.add_argument("--queue-on-error", action="store_true", help="Queue redacted session into local outbox when unreachable")
    p_po.add_argument("--no-flush-outbox", action="store_true", help="Skip flushing pending outbox after push")
    p_po.add_argument("--debounce", type=float, default=0.0, help="Skip if pushed within N seconds")
    p_po.add_argument("--timeout", type=float, default=5.0, help="HTTP timeout in seconds (default: 5)")
    p_po.add_argument("--quiet", action="store_true", help="Suppress human-readable output")
    p_po.add_argument("--json", action="store_true", help="Emit JSON output")
    p_po.set_defaults(func=_cmd_push_one)

    # flush-outbox
    p_fo = sub.add_parser("flush-outbox", help="Upload sessions queued offline in the local outbox")
    _add_conn_flags(p_fo)
    p_fo.add_argument("--data-dir", default=None)
    p_fo.add_argument("--batch-size", type=int, default=10)
    p_fo.add_argument("--timeout", type=float, default=15.0)
    p_fo.add_argument("--dry-run", action="store_true", help="Only report pending outbox count")
    p_fo.set_defaults(func=_cmd_flush_outbox)

    # sync-background
    p_sb = sub.add_parser("sync-background", help="Fail-open periodic incremental sync across all agents + outbox")
    _add_conn_flags(p_sb)
    p_sb.add_argument("--agents", default="antigravity,codex,claude-code,dsh,copilot")
    p_sb.add_argument("--limit", type=int, default=10)
    p_sb.add_argument("--data-dir", default=None)
    p_sb.add_argument("--timeout", type=float, default=3.0)
    p_sb.add_argument("--quiet", action="store_true")
    p_sb.set_defaults(func=_cmd_sync_background)

    # hook
    p_hk = sub.add_parser("hook", help="Fail-open lifecycle hook entrypoint for Antigravity / Claude Code / Codex / Copilot")
    p_hk.add_argument("event", choices=["session-start", "stop"], help="Hook lifecycle event")
    p_hk.add_argument("--agent", choices=["antigravity", "claude-code", "codex", "copilot"], default="antigravity")
    p_hk.add_argument("--local-db", action="store_true")
    p_hk.add_argument("--data-dir", default=None)
    p_hk.add_argument("--timeout", type=float, default=1.5)
    p_hk.add_argument("--debounce", type=float, default=20.0)
    p_hk.set_defaults(func=_cmd_hook)

    # tunnel
    p_tun = sub.add_parser("tunnel", help="Manage or inspect the automatic SSH port-forwarding tunnel")
    p_tun.add_argument(
        "tunnel_action",
        choices=["status", "up", "down", "run"],
        nargs="?",
        default="status",
        help="Tunnel action: status (default), up, down, or run (foreground)",
    )
    p_tun.add_argument("--server", default=None, help="Override local server URL")
    p_tun.add_argument("--ssh", default=None, help="Override SSH target")
    p_tun.add_argument("--ssh-port", type=int, default=None, help="Override SSH port")
    p_tun.add_argument("--ssh-remote-port", type=int, default=None, help="Override remote AgentHub port")
    p_tun.add_argument("--timeout", type=float, default=6.0, help="Handshake timeout in seconds (default: 6)")
    p_tun.add_argument("--quiet", action="store_true", help="Suppress human-readable output")
    p_tun.add_argument("--json", action="store_true", help="Emit JSON output")
    p_tun.set_defaults(func=_cmd_tunnel)

    # plugin
    p_pl = sub.add_parser("plugin", help="Install, uninstall, or diagnose AgentHub plugins across all agents")
    pl_sub = p_pl.add_subparsers(dest="plugin_action", required=True)
    plugin_targets = ["all", "antigravity", "claude-code", "codex", "dsh", "copilot", "sync-daemon", "ssh-tunnel"]

    p_pl_in = pl_sub.add_parser("install", help="Install agent plugin integrations (or 'all' for every detected agent)")
    p_pl_in.add_argument("target", choices=plugin_targets, default="all", nargs="?")
    p_pl_in.add_argument("--target-dir", default=None, help="Custom plugin installation directory (antigravity only)")
    p_pl_in.add_argument("--home-dir", default=None, help="Override home directory (for testing)")
    p_pl_in.add_argument("--interval", type=int, default=180, help="Sync daemon interval in seconds (default: 180)")
    p_pl_in.add_argument("--no-load", action="store_true", help="Write daemon unit without invoking launchctl/systemctl")
    p_pl_in.set_defaults(func=_cmd_plugin)

    p_pl_un = pl_sub.add_parser("uninstall", help="Uninstall agent plugin integrations")
    p_pl_un.add_argument("target", choices=plugin_targets, default="all", nargs="?")
    p_pl_un.add_argument("--target-dir", default=None)
    p_pl_un.add_argument("--home-dir", default=None)
    p_pl_un.add_argument("--no-load", action="store_true")
    p_pl_un.set_defaults(func=_cmd_plugin)

    p_pl_doc = pl_sub.add_parser("doctor", help="Check server health, outbox backlog, and all agent plugin setups")
    _add_conn_flags(p_pl_doc)
    p_pl_doc.add_argument("--plugin-dir", default=None)
    p_pl_doc.add_argument("--home-dir", default=None)
    p_pl_doc.add_argument("--json", action="store_true")
    p_pl_doc.set_defaults(func=_cmd_plugin)

    return parser


def _ensure_utf8_stdio() -> None:
    if os.name != "nt":
        return
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        enc = getattr(stream, "encoding", None) or ""
        if enc.lower().replace("-", "") != "utf8" and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(_normalize_backup_argv(raw_argv))
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
