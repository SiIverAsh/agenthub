---
name: agenthub
description: Use AgentHub to browse cross-host multi-agent session trees, search offline host transcripts, inspect session details and dirty patches, update node summaries/merge nodes, and troubleshoot automatic multi-agent session sync.
---

# AgentHub Cross-Host Session Hub

AgentHub unifies redacted session histories from **Antigravity**, **Codex CLI**, **Claude Code**, and **DeepSeek Harness (DSH)** across multiple hosts into a single project-rooted session tree (DAG).

## Available MCP Tools (`agenthub`)

- `list_projects()` — List tracked repositories/folders and host/session counts.
- `project_status(project_id, limit=5)` — Recent sessions, online/offline hosts, active branches, and dirty-patch nodes.
- `get_project_tree(project_id)` — Full session DAG (nodes, lanes, edges, branches).
- `inspect_node(node_id, max_turns=20)` — Inspect summary, todos, files, dirty patch, and redacted transcript excerpt (works for offline hosts).
- `search_sessions(query, project_id?, host_id?, agent?, limit=15)` — Full-text search across all synced hosts and agents.
- `edit_node(node_id, title?, handoff_summary?, status?, branch?, todos?)` — Update node metadata, summary, or todo checklist.
- `create_merge_node(project_id, parent_ids, title, branch="main", handoff_summary?, todos?, files?)` — Create a merge milestone combining parallel branches.
- `sync_session(session_id, agent="claude-code", transcript_path?, cwd?, include_dirty=false)` — Immediately redact and push a specific local session.

## Rules of Use

- Consult AgentHub MCP tools when asked about progress, decisions, or transcripts from another machine, an offline host, or another coding agent instead of guessing.
- Never automatically apply a remote node's `dirty_patch` without explicit user confirmation.
- If the server is unreachable (for example, the SSH tunnel is closed), report the connection issue clearly instead of inventing session history.

## CLI Diagnostics

- `aghub plugin doctor` — Check config, SSH tunnel state, server health, outbox backlog, and all installed agent integrations (`antigravity`, `claude-code`, `codex`, `copilot`, `dsh`, `sync-daemon`, `ssh-tunnel`).
- `aghub init --ssh <user@host>` / `aghub tunnel up` — Configure or start automatic non-interactive SSH port forwarding.
- `aghub flush-outbox` — Upload any redacted sessions queued while offline.
