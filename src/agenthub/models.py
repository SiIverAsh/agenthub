"""Pydantic data models shared across storage, API, CLI, and MCP."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field

NodeStatus = Literal["done", "running", "paused", "merged", "archived"]
EdgeType = Literal["explicit", "git_inferred", "merge"]


class TranscriptTurn(BaseModel):
    role: str = Field(..., description="user | agent | tool | system")
    text: str
    timestamp: str | None = None
    model: str | None = None


class HostHeartbeatRequest(BaseModel):
    host_id: str
    hostname: str | None = None
    os: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class HostInfo(BaseModel):
    host_id: str
    hostname: str
    os: str = ""
    last_seen_at: str
    online: bool = False
    local_path: str | None = None
    node_count: int = 0


class ProjectSummary(BaseModel):
    project_id: str
    name: str
    remote_url: str | None = None
    root_commit: str | None = None
    host_count: int = 0
    online_host_count: int = 0
    node_count: int = 0
    branch_count: int = 0
    dirty_node_count: int = 0
    updated_at: str


class SessionPushItem(BaseModel):
    node_id: str | None = None
    short_label: str | None = None
    project_id: str
    project_name: str
    remote_url: str | None = None
    root_commit: str | None = None
    host_id: str
    hostname: str | None = None
    os: str | None = None
    local_path: str | None = None
    agent: str
    source_session_id: str
    branch: str = "main"
    start_commit: str | None = None
    end_commit: str | None = None
    status: NodeStatus = "done"
    is_merge: bool = False
    title: str
    handoff_summary: str = ""
    todos: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    parent_ids: list[str] = Field(default_factory=list)
    edge_type: EdgeType = "explicit"
    started_at: str | None = None
    ended_at: str | None = None
    dirty_patch: str | None = Field(default=None, max_length=512_000)
    transcript: list[TranscriptTurn] = Field(default_factory=list, max_length=500)
    redaction_count: int = 0


class SessionPushBatchRequest(BaseModel):
    sessions: list[SessionPushItem] = Field(..., max_length=200)
    infer_git_edges: bool = True


class SessionPushResult(BaseModel):
    node_id: str
    short_label: str
    project_id: str
    created: bool
    updated: bool
    skipped: bool
    inferred_parents: list[str] = Field(default_factory=list)


class SessionPushBatchResponse(BaseModel):
    results: list[SessionPushResult]
    created_count: int
    updated_count: int
    skipped_count: int


class SessionNodeSummary(BaseModel):
    node_id: str
    short_label: str
    project_id: str
    host_id: str
    agent: str
    source_session_id: str
    branch: str
    start_commit: str | None = None
    end_commit: str | None = None
    has_dirty_patch: bool = False
    status: NodeStatus = "done"
    is_merge: bool = False
    title: str
    handoff_summary: str = ""
    todos: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    parent_ids: list[str] = Field(default_factory=list)
    started_at: str
    ended_at: str
    updated_at: str
    turn_count: int = 0
    redaction_count: int = 0
    lane: int = 0


class SessionEdge(BaseModel):
    parent_id: str
    child_id: str
    edge_type: EdgeType = "explicit"


class SessionNodeDetail(SessionNodeSummary):
    project_name: str
    host_online: bool = False
    host_last_seen_at: str | None = None
    host_local_path: str | None = None
    dirty_patch: str | None = None
    transcript: list[TranscriptTurn] = Field(default_factory=list)
    ancestry: list[SessionNodeSummary] = Field(default_factory=list)


class ProjectGraphResponse(BaseModel):
    project: ProjectSummary
    hosts: list[HostInfo]
    nodes: list[SessionNodeSummary]
    edges: list[SessionEdge]
    branches: list[str]


class MergeNodeRequest(BaseModel):
    project_id: str
    parent_ids: list[str] = Field(..., min_length=1)
    host_id: str
    agent: str = "antigravity"
    branch: str = "main"
    title: str
    handoff_summary: str = ""
    todos: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    end_commit: str | None = None


class UpdateNodeRequest(BaseModel):
    title: str | None = None
    handoff_summary: str | None = None
    todos: list[str] | None = None
    status: NodeStatus | None = None
    branch: str | None = None


class SearchHit(BaseModel):
    node_id: str
    short_label: str
    project_id: str
    project_name: str
    host_id: str
    host_online: bool
    agent: str
    branch: str
    title: str
    status: NodeStatus
    has_dirty_patch: bool
    ended_at: str
    snippet: str


class CheckoutResponse(BaseModel):
    node_id: str
    short_label: str
    project_id: str
    project_name: str
    target_agent: str
    ancestry: list[SessionNodeSummary]
    has_dirty_patch: bool
    dirty_patch: str | None = None
    handoff_markdown: str
    cli_command: str


class ProjectStatusResponse(BaseModel):
    project: ProjectSummary
    hosts: list[HostInfo]
    recent_nodes: list[SessionNodeSummary]
    dirty_nodes: list[SessionNodeSummary]
    active_branches: list[str]


class BindProjectPathRequest(BaseModel):
    host_id: str
    local_path: str
    target_project_id: str
    target_project_name: str | None = None
    source_project_id: str | None = None


class ProjectBindingInfo(BaseModel):
    host_id: str
    local_path: str
    target_project_id: str
    created_at: str


class MergeProjectsRequest(BaseModel):
    source_project_id: str
    target_project_id: str


class MergeProjectsResponse(BaseModel):
    source_project_id: str
    target_project_id: str
    target_project_name: str
    moved_nodes: int
    bindings_created: int

