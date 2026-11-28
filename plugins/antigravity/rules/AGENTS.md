# AgentHub Cross-Host Session Hub

- When the user asks about progress, decisions, or sessions from another machine, an offline host, or another coding agent (Codex, Claude Code, DeepSeek/DSH), consult AgentHub MCP tools (`project_status`, `get_project_tree`, `search_sessions`, `inspect_node`) instead of guessing.
- Never apply a remote node's `dirty_patch` to the local working tree automatically; summarize what the patch contains and wait for explicit user confirmation first.
- When finishing a major milestone, update the node's summary and todos via `edit_node` (or unite parallel branches via `create_merge_node`) when helpful.
- If AgentHub tools report the server is unreachable (for example, the SSH tunnel is closed), report the connection issue clearly rather than inventing historical session context.
