<div align="center">

# AgentHub

**GitHub tracks *what* changed in your code. AgentHub tracks *why* and *how* different AI agents on different machines thought and talked about it.**

[简体中文](README.md) | **English**

<p>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/MCP-App%20%26%20Server-6366F1" alt="MCP App & Server" />
  <img src="https://img.shields.io/badge/License-MIT-22C55E" alt="License: MIT" />
</p>

<img src="docs/assets/hero-demo.gif" width="840" alt="AgentHub Web UI Demo: Evolution Tree, Host Tree, Dirty Patch & Full-Text Search" />

</div>

If you switch between **multiple machines** (like your MacBook, a lab/company Linux server, or a desktop workstation) and use **multiple AI coding assistants** (Antigravity, Claude Code, Codex CLI, DeepSeek, etc.), you have probably run into moments like these:

- You solved a tricky issue with Claude Code on a remote server yesterday, and today on your MacBook the server is offline—leaving you with no way to check why it was designed that way.
- You used Codex for the first half of a feature in the morning and switched to Antigravity in the afternoon, and the two assistants have no idea what the other did unless you manually copy-paste context.
- You made half-finished edits on one machine without committing (`git commit`), switched computers, and forgot which files were touched.

**AgentHub is a lightweight, cross-host, multi-agent session hub built to solve exactly these problems.**

Grouped by **project**, it automatically collects, redacts, and organizes conversation histories from every machine and AI assistant into a GitHub-style **session evolution tree**. Even when the original machine is powered off or offline, you can still search, browse past transcripts, read handoff summaries, and inspect uncommitted code diffs (Dirty Patches) from your browser, terminal, or any AI assistant.

---

## Table of Contents

- [Key Features](#key-features)
- [Supported AI Assistants](#supported-ai-assistants)
- [3-Minute Local Demo (Zero Config)](#3-minute-local-demo-zero-config)
- [Getting Started: Connecting Your Machines](#getting-started-connecting-your-machines)
  - [Step 1: Start or Deploy the Server](#step-1-start-or-deploy-the-server)
  - [Step 2: Initialize Each Client Machine](#step-2-initialize-each-client-machine)
  - [Step 3: Scan and Push Existing Histories](#step-3-scan-and-push-existing-histories)
  - [Step 4: One-Command Plugin Install for Automatic Sync](#step-4-one-command-plugin-install-for-automatic-sync)
- [Daily Usage: Three Ways to Interact](#daily-usage-three-ways-to-interact)
  - [Option 1: Web UI & Antigravity Sidebar](#option-1-web-ui--antigravity-sidebar)
  - [Option 2: Ask Your AI Assistant Directly (MCP Tools)](#option-2-ask-your-ai-assistant-directly-mcp-tools)
  - [Option 3: CLI Quick Reference](#option-3-cli-quick-reference)
- [How It Works & FAQ](#how-it-works--faq)
- [Configuration & Environment Variables](#configuration--environment-variables)
- [Project Layout & Development](#project-layout--development)

---

## Key Features

- **Project-Rooted & Always Available Offline**: Sessions from any machine and any AI assistant for the same repository are grouped into one unified tree. Everything is stored centrally, so offline hosts remain searchable and readable.
- **Dual-View Web UI (Zero External CDN)**: Built-in GitHub-style Web UI and Antigravity sidebar app with light/dark themes, online/offline host filtering, and two views:
  - **Evolution Tree (DAG)**: Visualize how tasks branch, progress, and merge—just like a Git commit graph. Click any node to highlight its full ancestor chain.
  - **Host Ownership Tree**: Group sessions by `Host -> Agent` to quickly locate conversations from a specific machine.
- **Uncommitted Snapshot (Dirty Patch)**: Optionally attach uncommitted `git diff` changes (including newly created text files) to the latest session node of each project—handy for cross-machine handoffs (and **never** auto-applied to your local working tree without confirmation).
- **Double-Layer Secret Redaction**: Strictly idempotent redaction runs both client-side before upload and server-side before storage, scrubbing API keys, tokens, private keys, URL credentials, and env-var secrets into `[REDACTED:...]`.
- **Fail-Open Plugins & Offline Outbox**: Lifecycle hooks and a background sync daemon keep everything up to date silently. If the server or SSH tunnel is unreachable, redacted sessions are queued locally in `outbox/` and flushed automatically once connectivity returns.
- **Full-Text Search & Tiny Footprint**: Single-process FastAPI server + SQLite (`WAL` + `FTS5`) + zlib deduplicated blob storage. Runs comfortably in a few hundred MB of RAM and backs up cleanly in one command.

---

## Supported AI Assistants

| AI Assistant / Source | Local History Scan & Push | One-Command Plugin (MCP / Auto-Sync) | Notes |
| --- | :---: | :---: | --- |
| **Antigravity** | Yes | Yes | Includes sidebar & global-bar MCP App UI, `SessionStart`/`Stop` hooks, rules, and Skill |
| **Claude Code** | Yes | Yes | Full support for `subagents/` archiving and parent-child linking; MCP + Hooks + Skill |
| **Codex CLI** | Yes | Yes | Installs MCP + Skill while preserving your existing `notify` and other settings |
| **GitHub Copilot** | Yes | Yes | Scans Copilot CLI / Desktop App (`~/.copilot`) and VS Code Copilot Chat (`chatSessions`); parent links, checkpoint commits, and Skill |
| **DeepSeek Harness (`dsh`)** | Yes | Yes | Configures MCP wrapper + shared Skill without overwriting your `AGENTS.md` |
| **DeepSeek / ChatGPT Web & Others** | File Import | — | Import `.md` / `.json` / `.jsonl` exports via `aghub import-file` |

---

## 3-Minute Local Demo (Zero Config)

Want to try it out locally first without a remote server? You only need Python 3.11+ and [`uv`](https://docs.astral.sh/uv/).

```bash
# 1. Clone the repo and install dependencies
git clone https://github.com/SiIverAsh/agenthub.git
cd agenthub
uv sync --extra dev

# 2. Start the local server with a seeded demo repository (paper_draft)
uv run aghub serve --host 127.0.0.1 --port 8765 --seed-demo
```

Open **`http://127.0.0.1:8765`** in your browser to explore the `paper_draft` demo—try switching between Evolution Tree / Host Tree, searching, editing nodes, and creating a merge node.

### Preview Local Session History (Read-Only, No Network)

In another terminal, run a read-only dry scan:

```bash
uv run aghub scan --agents antigravity,codex,claude-code,dsh,copilot
```

This scans local assistant histories and prints a summary in your terminal showing:
- How many projects and sessions were discovered;
- How many secrets (such as API keys) were detected and redacted client-side.

Nothing is modified on disk and nothing is uploaded.

---

## Getting Started: Connecting Your Machines

A typical multi-host setup is simple: run the AgentHub server on an always-on Linux box, and connect your laptops/workstations over an SSH tunnel (or private network).

<div align="center">
  <img src="docs/assets/architecture-flow-en.gif" width="840" alt="AgentHub Cross-Host Bidirectional Data Flow" />
</div>

<details>
<summary>View text-based architecture diagram (Mermaid)</summary>

```mermaid
flowchart LR
    classDef client fill:#1e293b,stroke:#6366f1,stroke-width:1.5px,color:#e2e8f0
    classDef redact fill:#0f172a,stroke:#10b981,stroke-width:1.5px,color:#a7f3d0
    classDef outbox fill:#27272a,stroke:#f59e0b,stroke-dasharray:4 3,color:#fde68a
    classDef hub fill:#1e1b4b,stroke:#818cf8,stroke-width:2px,color:#e0e7ff
    classDef ui fill:#0c4a6e,stroke:#38bdf8,stroke-width:1.5px,color:#e0f2fe

    subgraph M1["💻 Daily Driver (MacBook / Windows)"]
        A1["🤖 Antigravity / Copilot / Codex / Claude"]:::client
        R1["🛡️ Hooks & Sync Daemon\n(Read-Only Scan + Secret Redaction)"]:::redact
        Q1["📦 Offline Outbox"]:::outbox
        A1 --> R1
        R1 -. "Queue if offline" .-> Q1
    end

    subgraph M2["🖥️ Compute Server (Linux GPU / Workstation)"]
        A2["🤖 Claude Code / Codex / DeepSeek"]:::client
        R2["🛡️ Hooks & Sync Daemon\n(Read-Only Scan + Secret Redaction)"]:::redact
        Q2["📦 Offline Outbox"]:::outbox
        A2 --> R2
        R2 -. "Queue if offline" .-> Q2
    end

    subgraph Hub["☁️ AgentHub Central Hub (Default 127.0.0.1:8765)"]
        S["⚡ FastAPI Server\nSQLite FTS5 Search + zlib Blobs"]:::hub
        V["🌳 Evolution & Host Trees + Dirty Patch"]:::ui
        MCP["🔌 Web UI & Agent Sidebar (MCP)"]:::ui
        S --- V
        S --- MCP
    end

    R1 -- "🔐 SSH Tunnel + Token Push" --> S
    Q1 -. "Auto-flush when online" .-> S
    R2 -- "🔐 Local / SSH Tunnel Push" --> S
    Q2 -. "Auto-flush when online" .-> S
    MCP -. "🔍 Query any host (even offline)" .-> A1
```

</details>

> **Only using one machine?** You can run `aghub serve` locally, or pass `--local-db` to CLI/MCP commands to read and write the local SQLite store directly without a background server.

### Step 1: Start or Deploy the Server

The repo includes a `systemd` unit template and an SSH deployment script ([`deploy/deploy-systemd.sh`](deploy/deploy-systemd.sh), [`deploy/agenthub.service`](deploy/agenthub.service)).

Prerequisites: `uv` installed on the target Linux server and passwordless SSH access.

```bash
SSH_TARGET="user@your-server.example.com" \
SSH_PORT="22" \
REMOTE_BASE="/data/agenthub" \
./deploy/deploy-systemd.sh
```

The script automatically:
1. Packages and uploads the source and runs `uv sync --no-dev`;
2. Generates a random Bearer token in `/data/agenthub/.env` on first deploy (`chmod 0600`);
3. Installs and starts `agenthub.service` (bound to `127.0.0.1:8765` by default, capped at `MemoryMax=512M`);
4. Verifies `/api/health`.

<details>
<summary>Optional deployment environment variables</summary>

- `AGENTHUB_PORT`: Server port (default `8765`)
- `SERVICE_USER`: Run the systemd unit as a dedicated non-root user (e.g., `agenthub`)
- `UV_DEFAULT_INDEX`: Custom PyPI mirror URL

</details>

**Connect securely from your laptop via automatic SSH tunnel**:

As long as passwordless SSH key login (or an `~/.ssh/config` Host alias) is configured, **you don't need to keep a manual `ssh -N -L` terminal open**: pass `--ssh` during `aghub init` in Step 2, and AgentHub will establish a non-interactive SSH tunnel automatically on demand (for CLI, MCP, hooks, and background sync) as well as optionally install a persistent auto-reconnecting service.

*(Check `AGENTHUB_TOKEN` in `/data/agenthub/.env` on the server for the next step; to open the Web UI immediately, run `uv run aghub tunnel up` after `init` and visit `http://127.0.0.1:8765`.)*

### Step 2: Initialize Each Client Machine

Run `aghub init` once on each machine you want to sync, giving it a recognizable `--host-id` and optional `--ssh` target:

```bash
uv run aghub init \
  --server http://127.0.0.1:8765 \
  --host-id MacBook \
  --token "<your-AGENTHUB_TOKEN>" \
  --ssh user@your-server.example.com
```

> Optional flags: `--ssh-port 2222` (omit to respect `~/.ssh/config` or port 22), `--ssh-remote-port 8765`, `--ssh-identity ~/.ssh/id_ed25519`. Manage or inspect the tunnel anytime via `uv run aghub tunnel status|up|down`.

To exclude private directories from automatic syncing (repeatable):

```bash
uv run aghub init \
  --exclude-path ~/private_notes \
  --exclude-path ~/company_secrets
```

Settings are saved to `~/.config/agenthub/config.toml` with `0600` permissions.

### Step 3: Scan and Push Existing Histories

Upload existing sessions from the current machine:

```bash
# Push up to 50 recent sessions per agent and attach uncommitted git diffs to the latest session per project
uv run aghub push --agents antigravity,codex,claude-code,dsh,copilot --include-dirty

# Or push all historical sessions without limit
uv run aghub push --all --include-dirty

# Preview without uploading
uv run aghub push --all --dry-run
```

Pushes are **idempotent**: running `aghub push` again will not create duplicate nodes and only updates sessions that changed.

### Step 4: One-Command Plugin Install for Automatic Sync

Once historical sessions are pushed, install the plugins so syncing runs automatically:

```bash
# Auto-detect installed agents, wire up MCP/hooks/skills, and install the background sync daemon
uv run aghub plugin install all
```

You can also install or uninstall individual targets (`antigravity`, `claude-code`, `codex`, `copilot`, `dsh`, `sync-daemon`, `ssh-tunnel`, `all`):

```bash
uv run aghub plugin install antigravity
uv run aghub plugin install ssh-tunnel
uv run aghub plugin uninstall codex
```

**What happens automatically after installation?**
- **Auto SSH tunnel (when `--ssh` is configured)**: CLI, MCP, and hooks bring up the background SSH tunnel on demand (`BatchMode=yes`), and `install all` registers a persistent auto-reconnecting service (`launchd` `KeepAlive` on macOS / `systemd --user` on Linux) that reconnects automatically after sleep or network changes.
- **On `SessionStart`**: Sends a host heartbeat and briefly notifies your assistant if another machine has newer sessions or uncommitted dirty patches for the current project.
- **On `Stop`**: Non-blockingly redacts and pushes the finished session in the background (with a 20s debounce); queues locally if the server is offline.
- **Background `sync-daemon`**: Periodically (every 180s by default, configurable via `--interval`) syncs incremental updates across all adapters, sends heartbeats, and flushes the offline outbox.

Run `doctor` to verify everything is healthy:

```bash
uv run aghub plugin doctor
```

---

## Daily Usage: Three Ways to Interact

### Option 1: Web UI & Antigravity Sidebar

- **Browser**: Open `http://127.0.0.1:8765` (enter your Bearer token if authentication is enabled).
- **Antigravity Sidebar**: After installing the `antigravity` plugin, **AgentHub** appears in the global bar and auxiliary side pane (or ask the assistant to call `open_agenthub`).

Inside the UI you can:
1. Switch projects or run full-text search across all hosts and agents;
2. Toggle between **Evolution Tree** (time & branch DAG) and **Host Tree** (grouped by machine & agent);
3. Click any node to highlight its ancestor chain and inspect its **handoff summary, todos, touched files, dirty patch, and redacted transcript**;
4. Edit node metadata inline or create a **Merge node** combining parallel branches.

### Option 2: Ask Your AI Assistant Directly (MCP Tools)

With plugins installed, you can ask your AI assistant in plain language:

- *"Check what we discussed on the lab Linux server for this project recently."*
- *"Search across all machines for any session mentioning `attention mask`."*
- *"Inspect node `S3` and summarize its dirty patch—do not apply it automatically."*
- *"Update node `S5` summary with our conclusion and mark its status as done."*

When you ask your AI assistant about cross-host history, the AgentHub sidebar opens right beside the conversation so you can inspect nodes, patches, and transcripts without leaving your chat:

<div align="center">
  <img src="docs/assets/sidebar-demo.gif" width="840" alt="Agent Conversation + AgentHub MCP App Sidebar Demo" />
</div>

The Stdio MCP Server exposes **9 model-visible tools**:

| Category | Tool | Purpose |
| --- | --- | --- |
| UI | `open_agenthub` | Open the interactive session tree UI in the Antigravity sidebar / global pane |
| Read | `list_projects` | List all tracked projects with host and session counts |
| Read | `project_status` | Concise cross-host status (online hosts, active branches, recent nodes, dirty patches) |
| Read | `get_project_tree` | Fetch the full session DAG (nodes, lanes, edges, branches) for a project |
| Read | `inspect_node` | Inspect summary, todos, files, dirty patch, and transcript excerpt (works for offline hosts) |
| Read | `search_sessions` | Full-text search across all synced hosts and agents |
| Write | `edit_node` | Update node title, handoff summary, status, branch, or todo list |
| Write | `create_merge_node` | Create a Merge milestone uniting multiple parallel branch nodes |
| Sync | `sync_session` | Immediately redact and push a specific local session (queues offline if unreachable) |

### Option 3: CLI Quick Reference

<div align="center">
  <img src="docs/assets/cli-demo.gif" width="800" alt="AgentHub CLI Demo: status, tree, and search" />
</div>

#### Inspect & Search

```bash
# Show cross-host status for the current directory's project
uv run aghub status

# Print a GitHub-style ASCII session tree in the terminal
uv run aghub tree

# Full-text search across all hosts and agents
uv run aghub search "ablation"
uv run aghub search "timeout" --agent claude-code --host Lab-4090
```

#### Edit Nodes & Create Merges

```bash
# Update node status (done / running / paused / merged / archived), summary, and todos
uv run aghub edit S3 \
  --status done \
  --summary "Verified ablation results; RoPE scaling is more stable" \
  --todo "Add error bars to Table 3"

# Unite multiple branch nodes into a merge milestone
uv run aghub merge \
  --parents S2,S3 \
  --branch main \
  --title "Merge data cleaning and ablation findings" \
  --summary "Both branches aligned; ready for paper drafting"
```

#### Import Web Chat Exports (DeepSeek / ChatGPT / etc.)

Supports `.md`, `.markdown`, `.txt`, `.json` (including ChatGPT/DeepSeek `mapping` trees), and `.jsonl`:

```bash
uv run aghub import-file ./deepseek_chat.md \
  --project ~/workspace/paper_draft \
  --agent deepseek \
  --branch exp/ablation
```

#### Outbox & Backups

```bash
# Check and flush sessions queued while offline
uv run aghub flush-outbox --dry-run
uv run aghub flush-outbox

# Create a full consistent backup (.tar.gz includes SQLite index + blobs/ transcripts & patches)
uv run aghub backup ./agenthub-backup.tar.gz
```

---

## How It Works & FAQ

### 1. Will my API keys, passwords, or private keys be uploaded?

**No.** Redaction runs twice—client-side (`redactor.py`) before upload and server-side before storage—and is strictly idempotent. It scrubs:
- Model & cloud keys: OpenAI, Anthropic, Google API Key, AWS Access Key, Stripe, Hugging Face Token;
- Dev & platform tokens: GitHub, GitLab, NPM, PyPI, Slack, AgentHub Token;
- Generic secrets: PEM private keys (`BEGIN ... PRIVATE KEY`), HTTP `Bearer` / `Basic` headers, JWTs, URL credentials, and env-var assignments (`*_API_KEY=...`, `*_SECRET=...`, `*_TOKEN=...`, `PASSWORD=...`).

You can also exclude sensitive folders via `aghub init --exclude-path <dir>`, bind the server strictly to `127.0.0.1` behind an SSH tunnel + Bearer token, and rest assured that remote `dirty_patch` diffs are **never** auto-applied without explicit confirmation.

### 2. How does AgentHub match the same project across machines with different folder names?

`git_anchor.py` resolves project identity in priority order:

1. **Monorepo subdirectory anchor**: If a `.agenthub-project` file exists in the target directory itself, it takes precedence;
2. **Normalized Git remote URL**: Extracts and normalizes `git remote` (SSH/HTTPS, with/without port or `.git`) into a canonical ID such as `github:owner/paper_draft`. Works even when local folder names differ or a clone is shallow (`--depth 1`);
3. **Local-only Git / non-Git folders**: Falls back to repo-root `.agenthub-project` -> Git root commit hash -> normalized full path hash.

For non-Git folders, you have three ways to align projects across hosts:

```bash
# Option A: Write a .agenthub-project anchor file into the folder
uv run aghub link ./my_notes --name vlm_notes

# Option B: Bind a local path on this host to an existing cloud project
uv run aghub bind /data/ablation_1127 --to vlm_notes

# Option C: Merge two cloud projects into one unified tree (with a persistent alias)
uv run aghub merge-projects ablation_1127 --into vlm_notes
```

### 3. What happens if my SSH tunnel is closed or I am offline?

Hooks and `sync-daemon` are designed to **fail open**:
- They never block or throw errors into your AI assistant UI when the server is unreachable;
- `Stop` hooks save the redacted session into `~/.local/share/agenthub/outbox/` (`0600` permissions);
- Queued sessions are automatically flushed on the next successful sync, or manually via `uv run aghub flush-outbox`.

### 4. What is the difference between `.tar.gz` and `.db` backups?

- `aghub backup backup.tar.gz` (**recommended**): Full consistent backup containing both the SQLite metadata/FTS5 index and `blobs/` (compressed transcripts and patches).
- `aghub backup backup.db`: SQLite metadata/index only (does not include `blobs/`).

---

## Configuration & Environment Variables

Client config is stored at `~/.config/agenthub/config.toml` (created by `aghub init`), and every option can be overridden by environment variables:

| `config.toml` Key | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| — | `AGENTHUB_CONFIG` | `~/.config/agenthub/config.toml` | Override config file path |
| `server_url` | `AGENTHUB_SERVER` | `http://127.0.0.1:8765` | AgentHub server URL |
| `token` | `AGENTHUB_TOKEN` | *(empty)* | Bearer token (also read by `aghub serve`) |
| `host_id` | `AGENTHUB_HOST_ID` | Machine hostname | Host display name in session trees (e.g., `MacBook`, `Lab-4090`) |
| `data_dir` | `AGENTHUB_DATA_DIR` | `~/.local/share/agenthub` | Data directory for server storage and client outbox |
| `exclude_paths` | `AGENTHUB_EXCLUDE_PATHS` | `[]` | Directory prefixes excluded from automatic sync (comma-separated in env) |
| `ssh.target` | `AGENTHUB_SSH_TARGET` | *(empty)* | SSH target (`user@host` or `~/.ssh/config` Host alias) for automatic tunneling |
| `ssh.port` | `AGENTHUB_SSH_PORT` | *(unset)* | Optional SSH port (omit to use default 22 or `~/.ssh/config` `Port`) |
| `ssh.remote_host` | `AGENTHUB_SSH_REMOTE_HOST` | `127.0.0.1` | Remote bind address on the SSH server |
| `ssh.remote_port` | `AGENTHUB_SSH_REMOTE_PORT` | `8765` | Remote AgentHub port on the SSH server |
| `ssh.identity_file` | `AGENTHUB_SSH_IDENTITY_FILE` | *(empty)* | Optional SSH private key path (`-i`) |
| `ssh.auto_tunnel` | `AGENTHUB_SSH_AUTO_TUNNEL` | `true` | Automatically open SSH tunnel on demand when local port is closed |

---

## Project Layout & Development

```text
agenthub/
├── src/agenthub/
│   ├── adapters/       # Read-only local history scanners & generic file importer
│   ├── cli/            # `aghub` CLI entrypoint
│   ├── mcp/            # Stdio MCP server & bundled MCP App HTML
│   ├── server/         # FastAPI REST API & zero-CDN Web UI
│   ├── storage/        # SQLite (WAL + FTS5) + zlib deduplicated blob store
│   ├── git_anchor.py   # Cross-host project identity & dirty patch capture
│   ├── redactor.py     # Idempotent secret redaction engine
│   ├── outbox.py       # Offline queue & debounce helpers
│   ├── ssh_tunnel.py   # Non-interactive on-demand & persistent SSH tunnel manager
│   └── plugin_ops.py   # Multi-agent plugin installers, hooks, daemon & doctor
├── plugins/            # Antigravity / Claude Code / shared Skill manifests & scripts
├── ui/mcp-app/         # Antigravity sidebar MCP App frontend source & build script
├── deploy/             # systemd unit template & SSH deployment script
└── tests/              # Unit & integration tests
```

### Run Tests

```bash
uv run pytest -v
```

### Rebuild the Antigravity Sidebar MCP App

```bash
npm --prefix ui/mcp-app install
npm --prefix ui/mcp-app run build
```

---

## License

[MIT](LICENSE)
