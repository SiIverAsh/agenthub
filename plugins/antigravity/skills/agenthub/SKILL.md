---
name: agenthub
description: Use AgentHub to browse cross-host multi-agent session trees, search offline host transcripts, inspect session details and dirty patches, update node summaries/merge nodes, and troubleshoot automatic multi-agent session sync.
---

# AgentHub Plugin Workflow

AgentHub aggregates redacted sessions from Antigravity, Codex CLI, Claude Code, and DeepSeek (DSH) across hosts into a GitHub-style project session DAG.

## Automatic Sync

- **Antigravity / Claude Code hooks**: `SessionStart` sends a best-effort heartbeat and alerts only when another host has new activity or a `dirty_patch`; `Stop` spawns a detached background `aghub push-one` (client-side redacted, debounced, queued offline to `~/.local/share/agenthub/outbox/` when unreachable).
- **Universal background sync (`sync-daemon`)**: Periodically flushes the outbox and incrementally syncs recent Antigravity, Codex, Claude Code, and DeepSeek (DSH) sessions when the hub is reachable.

## Available MCP Tools

UI & read tools:
- `open_agenthub(project_id?, node_id?, view="graph")` — Open the interactive AgentHub session tree MCP App in the Antigravity sidebar or side pane.
- `list_projects()` — List tracked repositories/folders and host/session counts.
- `project_status(project_id, limit=5)` — Recent sessions, online/offline hosts, active branches, and dirty-patch nodes.
- `get_project_tree(project_id)` — Full session DAG (nodes, lanes, edges, branches).
- `inspect_node(node_id, max_turns=20)` — Full metadata, summary, todos, files, dirty patch, and redacted transcript excerpt (works for offline hosts).
- `search_sessions(query, project_id?, host_id?, agent?, limit=15)` — Full-text search across all hosts and agents.

Write & sync tools:
- `edit_node(node_id, title?, handoff_summary?, status?, branch?, todos?)` — Update a node's summary, status, branch, or todo checklist.
- `create_merge_node(project_id, parent_ids, title, branch="main", handoff_summary?, todos?, files?)` — Create a merge milestone combining parallel branch explorations.
- `sync_session(session_id, agent="antigravity", transcript_path?, cwd?, include_dirty=false)` — Immediately redact and push a specific session.

## Troubleshooting

- Run `aghub plugin doctor` to inspect `~/.config/agenthub/config.toml`, SSH tunnel state, server `/api/health`, pending outbox queue, and all installed agent integrations (Antigravity, Claude Code, Codex, Copilot, DSH, sync-daemon, ssh-tunnel).
- Configure automatic SSH tunneling once via `aghub init --ssh <user@host>` (and optional `aghub plugin install ssh-tunnel` for persistent reconnect), or manage manually via `aghub tunnel status|up|down`, then run `aghub flush-outbox` to upload any sessions queued offline.
- To exclude private/temporary directories from automatic hook sync, configure `exclude_paths` via `aghub init --exclude-path <dir>`.
