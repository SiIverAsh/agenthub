# AgentHub (MVP)

> **GitHub 管代码怎么变（What changed），AgentHub 管不同主机上的不同 Agent 当时怎么想、怎么聊（Why & How）。**

AgentHub 是一个轻量的跨主机、多 Agent 会话中枢：以**项目文件夹**为根，把分布在 MacBook / Linux 服务器 / Windows 主机上的 **Antigravity、Codex、Claude Code、DeepSeek (DSH)** 等历史与实时会话自动脱敏、归拢并组织成类 GitHub 的**演进树（DAG）**与**归属树**——即使原主机已关机/离线，历史对话、节点摘要与未提交 `dirty patch` 依然随时可查、可中英文全文检索、可通过全 Agent 插件与侧边栏 UI 直接浏览。

## 核心能力

- **单进程服务端 + SQLite（WAL + FTS5）+ zlib 去重归档**：极轻占用，支持 Bearer Token 鉴权、跨主机在线心跳、中英文全文检索与含 `blobs/` 的完整一致性归档备份（`.tar.gz`）。
- **零外部 CDN 的类 GitHub Web UI & Antigravity 侧边栏 MCP App**：支持深浅主题、「演进树 / 归属树」双视图切换、主机在线/离线筛选、点选节点高亮祖先链、节点摘要 / Dirty Patch / 脱敏原文查阅、节点元数据在线编辑与创建 Merge 合流节点。
- **端侧 + 服务端双重幂等脱敏（`redactor.py`）**：上传前与入库前自动清洗 API Key（OpenAI / Anthropic / Google / Stripe / AWS）、GitHub / GitLab / HF / NPM / PyPI / Slack Token、Bearer / Basic Header、JWT、URL 凭据、Private Key 与环境变量密钥。
- **跨机项目自动对齐（`git_anchor.py`）**：优先按 **GitHub / Git 标准化 Remote URL**（支持 SSH / HTTPS / 带端口 URL，跨主机即使目录名不同或浅克隆 `--depth 1` 也能精准归一），无远端时依次回退至 `.agenthub-project` 锚点 → Git Root Commit → 规范路径哈希。
- **多 Agent 适配器**：开箱支持 **Antigravity**、**Codex CLI**、**Claude Code**（含 `subagents/` 独立归档与父子关联）、**DeepSeek Harness (`dsh`)** 原生只读扫描，以及 **DeepSeek / ChatGPT / Markdown / JSON / JSONL** 通用导入器。
- **全 Agent 插件 + CLI + Stdio MCP Server**：一键安装到 **Antigravity（含侧边栏 MCP App）**、**Claude Code（MCP + Hooks + Skill）**、**Codex CLI（MCP + Skill）**、**DeepSeek DSH（MCP Wrapper + Skill）** 与后台定时增量同步守护进程（`sync-daemon`）。

## 本地快速启动

```bash
# 1. 安装依赖
uv sync --extra dev

# 2. 启动本地服务端（带示例 paper_draft 仓库，便于立刻看交互）
uv run aghub serve --host 127.0.0.1 --port 8765 --seed-demo
# 浏览器访问 http://127.0.0.1:8765
```

### 扫描并推送本机历史会话

```bash
# 只读预扫（不联网），查看归属项目与脱敏统计
uv run aghub scan --agents antigravity,codex,claude-code,dsh

# 配置远端地址、Token 与本机名称（保存在 ~/.config/agenthub/config.toml，权限 0600）
uv run aghub init --server http://127.0.0.1:8765 --host-id MacBook --token "<your-token>"

# 脱敏并幂等推送到服务端（--include-dirty 仅将未提交 diff 附加到各项目最新一条会话）
uv run aghub push --agents antigravity,codex,claude-code,dsh --include-dirty

# 导入 DeepSeek / ChatGPT 导出的 Markdown 或 JSON
uv run aghub import-file ./deepseek_chat.md --project ~/workspace/paper_draft --agent deepseek --branch exp/ablation

# 查看当前目录跨主机摘要、终端树与编辑节点
uv run aghub status
uv run aghub tree
uv run aghub edit S3 --status done --summary "已完成消融结果核对"

# 非 GitHub 普通文件夹：生成本地锚点，或直接绑定/合并云端项目树
uv run aghub link ./my_notes --name vlm_notes
uv run aghub bind /data/ablation_1127 --to vlm_notes
uv run aghub merge-projects ablation_1127 --into vlm_notes

# 创建完整一致性归档备份（含 SQLite 索引 + blobs/ 对话与 Patch 原文）
uv run aghub backup ./agenthub-backup.tar.gz
```

## 部署到 Linux 服务器（systemd）

仓库内置了 `systemd` Unit 模板与 SSH 部署脚本（默认监听 `127.0.0.1:8765`）：

- [deploy/agenthub.service](deploy/agenthub.service)
- [deploy/deploy-systemd.sh](deploy/deploy-systemd.sh)

部署命令：

```bash
SSH_TARGET="user@your-server.example.com" \
SSH_PORT="22" \
REMOTE_BASE="/data/agenthub" \
./deploy/deploy-systemd.sh
```

部署完成后，在本机开启 SSH 隧道即可安全访问 Web UI、CLI 与 MCP：

```bash
ssh -N -L 8765:127.0.0.1:8765 -p 22 user@your-server.example.com
```

## 全 Agent 插件一键安装（Antigravity / Claude Code / Codex / DSH）

一条命令自动探测本机已安装的 Agent 并全部接线（保留原有配置如 Codex `notify` 与 DSH `AGENTS.md` 不受影响）：

```bash
# 一键安装全部检测到的 Agent 插件 + 后台定时增量同步守护进程
uv run aghub plugin install all

# 也可按需单独安装 / 卸载某个目标：
# antigravity | claude-code | codex | dsh | sync-daemon | all
uv run aghub plugin install antigravity
uv run aghub plugin uninstall codex

# 自检配置、服务端连通性、离线队列与所有 Agent 挂载状态
uv run aghub plugin doctor

# 手动补推离线期间缓存的脱敏会话
uv run aghub flush-outbox
```

MCP 暴露的 9 个模型可见工具：
- UI & 只读：`open_agenthub`（Antigravity 左侧全局栏 + 右侧边栏 MCP App）、`list_projects`、`project_status`、`get_project_tree`、`inspect_node`、`search_sessions`
- 写入与同步：`edit_node`、`create_merge_node`、`sync_session`

## 运行测试

```bash
uv run pytest -v
```
