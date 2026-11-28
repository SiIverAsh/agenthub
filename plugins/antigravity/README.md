# AgentHub Antigravity Plugin

Bundles the AgentHub MCP server (read + write/sync tools), fail-open `SessionStart`/`Stop` lifecycle hooks, lightweight rules, and the `agenthub` skill into a single toggleable Antigravity plugin.

## Quick Setup

```bash
# 1. Configure AgentHub client once (~/.config/agenthub/config.toml)
uv run aghub init --server http://127.0.0.1:8765 --host-id MacBook --token "<your-token>"

# 2. Install or refresh this plugin into ~/.gemini/config/plugins/agenthub/
uv run aghub plugin install antigravity

# 3. Verify health, outbox queue, and installed files
uv run aghub plugin doctor
```
