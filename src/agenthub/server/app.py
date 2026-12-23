"""FastAPI application exposing AgentHub REST API and GitHub-style Web UI."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse

from agenthub import __version__
from agenthub.config import DEFAULT_DATA_DIR
from agenthub.models import (
    BindProjectPathRequest,
    HostHeartbeatRequest,
    HostInfo,
    MergeNodeRequest,
    MergeProjectsRequest,
    MergeProjectsResponse,
    ProjectBindingInfo,
    ProjectGraphResponse,
    ProjectStatusResponse,
    ProjectSummary,
    SearchHit,
    SessionNodeDetail,
    SessionPushBatchRequest,
    SessionPushBatchResponse,
    UpdateNodeRequest,
)
from agenthub.storage.sqlite_store import SQLiteStore

STATIC_DIR = Path(__file__).parent / "static"


def create_app(
    data_dir: Path | str | None = None,
    auth_token: str | None = None,
    online_window_seconds: int = 300,
    frame_ancestors: str | None = None,
) -> FastAPI:
    resolved_data_dir = Path(
        data_dir or os.environ.get("AGENTHUB_DATA_DIR") or DEFAULT_DATA_DIR
    ).expanduser()
    resolved_token = auth_token if auth_token is not None else os.environ.get("AGENTHUB_TOKEN", "")
    # An embedding host (such as a desktop sidebar) needs the Web UI to render inside
    # its iframe, which X-Frame-Options forbids even for same-site origins. Setting this
    # to the host's origin switches to the CSP frame-ancestors equivalent instead.
    resolved_frame_ancestors = (
        frame_ancestors if frame_ancestors is not None
        else os.environ.get("AGENTHUB_FRAME_ANCESTORS", "")
    ).strip()
    store = SQLiteStore(resolved_data_dir, online_window_seconds=online_window_seconds)

    app = FastAPI(
        title="AgentHub",
        version=__version__,
        description="GitHub-style cross-host, multi-agent session tree hub.",
    )
    app.state.store = store
    app.state.auth_token = resolved_token

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if resolved_frame_ancestors:
            response.headers.setdefault(
                "Content-Security-Policy", f"frame-ancestors {resolved_frame_ancestors}"
            )
        else:
            response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    def verify_auth(
        authorization: Annotated[str | None, Header()] = None,
        x_agenthub_token: Annotated[str | None, Header()] = None,
    ) -> None:
        expected = app.state.auth_token
        if not expected:
            return
        provided = ""
        if authorization and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        elif x_agenthub_token:
            provided = x_agenthub_token.strip()
        if not provided or not secrets.compare_digest(provided, expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing Bearer token.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    @app.get("/", include_in_schema=False)
    def serve_ui() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/health")
    def health() -> dict[str, object]:
        return {
            "status": "ok",
            "version": __version__,
            "auth_required": bool(app.state.auth_token),
            "stats": store.stats(),
        }

    @app.post("/api/hosts/heartbeat", response_model=HostInfo, dependencies=[Depends(verify_auth)])
    def heartbeat(req: HostHeartbeatRequest) -> HostInfo:
        return store.record_heartbeat(req)

    @app.get("/api/projects", response_model=list[ProjectSummary], dependencies=[Depends(verify_auth)])
    def list_projects() -> list[ProjectSummary]:
        return store.list_projects()

    @app.post(
        "/api/projects/bind",
        response_model=ProjectBindingInfo,
        dependencies=[Depends(verify_auth)],
    )
    def bind_project_path(req: BindProjectPathRequest) -> ProjectBindingInfo:
        try:
            return store.bind_project_path(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/projects/merge",
        response_model=MergeProjectsResponse,
        dependencies=[Depends(verify_auth)],
    )
    def merge_projects(req: MergeProjectsRequest) -> MergeProjectsResponse:
        try:
            return store.merge_projects(req)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get(
        "/api/projects/{project_id:path}/bindings",
        response_model=list[ProjectBindingInfo],
        dependencies=[Depends(verify_auth)],
    )
    def list_project_bindings(project_id: str) -> list[ProjectBindingInfo]:
        try:
            return store.list_project_bindings(project_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get(
        "/api/projects/{project_id:path}/graph",
        response_model=ProjectGraphResponse,
        dependencies=[Depends(verify_auth)],
    )
    def get_project_graph(project_id: str) -> ProjectGraphResponse:
        try:
            return store.get_project_graph(project_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get(
        "/api/projects/{project_id:path}/status",
        response_model=ProjectStatusResponse,
        dependencies=[Depends(verify_auth)],
    )
    def get_project_status(
        project_id: str,
        limit: int = Query(default=5, ge=1, le=50),
    ) -> ProjectStatusResponse:
        try:
            return store.get_project_status(project_id, recent_limit=limit)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete(
        "/api/projects/{project_id:path}",
        dependencies=[Depends(verify_auth)],
    )
    def delete_project(project_id: str) -> dict[str, object]:
        try:
            return store.delete_project(project_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post(
        "/api/nodes/push",
        response_model=SessionPushBatchResponse,
        dependencies=[Depends(verify_auth)],
    )
    def push_nodes(req: SessionPushBatchRequest) -> SessionPushBatchResponse:
        try:
            return store.push_sessions(req)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post(
        "/api/nodes/merge",
        response_model=SessionNodeDetail,
        dependencies=[Depends(verify_auth)],
    )
    def merge_nodes(req: MergeNodeRequest) -> SessionNodeDetail:
        try:
            return store.create_merge_node(req)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get(
        "/api/nodes/{node_id}",
        response_model=SessionNodeDetail,
        dependencies=[Depends(verify_auth)],
    )
    def get_node(node_id: str) -> SessionNodeDetail:
        try:
            return store.get_node_detail(node_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.patch(
        "/api/nodes/{node_id}",
        response_model=SessionNodeDetail,
        dependencies=[Depends(verify_auth)],
    )
    def update_node(node_id: str, req: UpdateNodeRequest) -> SessionNodeDetail:
        try:
            return store.update_node(node_id, req)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete(
        "/api/nodes/{node_id}",
        dependencies=[Depends(verify_auth)],
    )
    def delete_node(node_id: str) -> dict[str, object]:
        try:
            return store.delete_node(node_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/search", response_model=list[SearchHit], dependencies=[Depends(verify_auth)])
    def search(
        q: str = Query(..., min_length=1),
        project_id: str | None = Query(default=None),
        host_id: str | None = Query(default=None),
        agent: str | None = Query(default=None),
        limit: int = Query(default=25, ge=1, le=100),
    ) -> list[SearchHit]:
        return store.search_sessions(
            query=q,
            project_id=project_id,
            host_id=host_id,
            agent=agent,
            limit=limit,
        )

    @app.post(
        "/api/demo/seed",
        response_model=ProjectGraphResponse,
        dependencies=[Depends(verify_auth)],
    )
    def seed_demo() -> ProjectGraphResponse:
        return store.seed_demo_paper_draft()

    return app
