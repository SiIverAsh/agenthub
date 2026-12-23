<div align="center">

# AgentHub

**GitHub 管代码怎么变（What changed），AgentHub 管不同电脑上的不同 AI 助手当时怎么想、怎么聊（Why & How）。**

**简体中文** | [English](README.en.md)

<p>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/MCP-App%20%26%20Server-6366F1" alt="MCP App & Server" />
  <img src="https://img.shields.io/badge/License-MIT-22C55E" alt="License: MIT" />
</p>

<img src="docs/assets/hero-demo.gif" width="840" alt="AgentHub Web UI 演示：演进树、归属树、Dirty Patch 与跨主机全文检索" />

</div>

如果你平时会在 **多台电脑**（比如自己的 MacBook、实验室/公司的 Linux 服务器、台式机）之间切换，而且同时用着 **多个 AI 编程助手**（Antigravity、Claude Code、Codex CLI、DeepSeek 等），你一定遇到过这种抓狂的瞬间：

- 昨天在服务器用 Claude Code 调通了一个方案，今天在 MacBook 上想接着改，服务器却关机/断网了，根本查不到当时为什么那样设计；
- 同一个项目里，上午用 Codex 写了前半段，下午换 Antigravity 写后半段，两个助手互相不知道对方干了什么，还得你手动复制粘贴上下文；
- 某台机器上改了一半代码还没 `git commit`，换台电脑想继续，却忘了改过哪些文件。

**AgentHub 就是为解决这些痛点而生的轻量级“跨电脑、多 AI 助手会话中枢”。**

它会以**项目**为单位，自动把你分散在各台机器、各个 AI 助手里的对话记录清洗脱敏后收集起来，画成一张像 Git 提交记录一样清晰的**会话演进树**——就算原来的电脑已经关机，你依然可以随时在浏览器、终端或任意 AI 助手里搜索、翻看历史对话、查看交接摘要和未提交代码补丁（Dirty Patch）。

---

## 目录

- [核心功能一览](#核心功能一览)
- [支持的 AI 助手](#支持的-ai-助手)
- [3 分钟本地体验（零配置试玩）](#3-分钟本地体验零配置试玩)
- [正式上手：把你的多台电脑连起来](#正式上手把你的多台电脑连起来)
  - [第 1 步：启动或部署服务端](#第-1-步启动或部署服务端)
  - [第 2 步：在每台电脑初始化配置](#第-2-步在每台电脑初始化配置)
  - [第 3 步：扫描并同步历史对话](#第-3-步扫描并同步历史对话)
  - [第 4 步：一键安装插件，实现无感自动同步](#第-4-步一键安装插件实现无感自动同步)
- [日常怎么用？三种打开方式](#日常怎么用三种打开方式)
  - [方式一：Web 界面 & Antigravity 侧边栏](#方式一web-界面--antigravity-侧边栏)
  - [方式二：直接在 AI 助手里提问（MCP 工具）](#方式二直接在-ai-助手里提问mcp-工具)
  - [方式三：命令行（CLI）速查](#方式三命令行cli速查)
- [你可能最关心的问题（原理与 FAQ）](#你可能最关心的问题原理与-faq)
- [备份到 Google Drive](#备份到-google-drive)
- [配置项与环境变量](#配置项与环境变量)
- [项目结构与本地开发](#项目结构与本地开发)

---

## 核心功能一览

- **按项目自动归拢，不怕电脑关机**：不管你在几台电脑上用过几个 AI 助手，同一个项目的对话会自动归到同一棵树下；数据统一存在中心库里，原主机离线也照样查得到。
- **双视图可视化界面（零外部依赖）**：内置类 GitHub 风格的 Web 界面与 Antigravity 侧边栏应用，支持深/浅色主题、主机在线/离线筛选，以及两种视图一键切换：
  - **演进树（DAG）**：像看 Git 分支图一样，看任务是怎么分叉、推进和合流（Merge）的；点任意节点即可高亮整条前因后果链路。
  - **归属树**：按「电脑 → AI 助手」分组，快速找某台机器上的对话。
- **未提交改动快照（Dirty Patch）**：支持顺手把当时还没 `git commit` 的代码差异（含新建的文本文件）附在最新会话节点上，换机器时一眼看清现场改了啥（且**绝不会**未经确认自动改动你的本地代码）。
- **上传前自动“打码”脱敏**：在离开本机前和存入服务端前会做双重脱敏，自动把 API Key、Token、私钥、带密码的 URL、环境变量密钥替换成 `[REDACTED:...]`。
- **装完插件自动跑，断网也不丢**：支持一键接管主流 AI 助手的生命周期钩子与定时后台同步；如果当时没连上服务器（比如 SSH 隧道没开），会话会先脱敏暂存在本地离线队列（`outbox`），网络恢复后自动补推，不会卡住你的 AI 助手。
- **中英文全文搜索 + 极轻资源占用**：单进程 FastAPI 服务 + SQLite（WAL + FTS5 全文索引）+ 压缩去重存储，几百 MB 内存就能稳稳跑起来，一条命令即可完整打包备份。

---

## 支持的 AI 助手

| AI 助手 / 来源 | 读取本地历史（扫描/推送） | 一键插件接入（MCP / 自动同步） | 说明 |
| --- | :---: | :---: | --- |
| **Antigravity** | 支持 | 支持 | 含侧边栏 & 全局栏 MCP App UI、`SessionStart`/`Stop` 钩子、规则与 Skill |
| **Claude Code** | 支持 | 支持 | 完整支持子代理（`subagents/`）独立归档与父子关联；含 MCP + Hooks + Skill |
| **Codex CLI** | 支持 | 支持 | 接入 MCP + Skill，且保留你原有的 `notify` 等配置不受影响 |
| **GitHub Copilot** | 支持 | 支持 | 支持 Copilot CLI / Desktop App (`~/.copilot`) 与 VS Code Copilot Chat (`chatSessions`)；含父子会话关联、Checkpoint Commit 与 Skill |
| **DeepSeek Harness (`dsh`)** | 支持 | 支持 | 自动配置 MCP Wrapper 与共享 Skill，不覆盖原有 `AGENTS.md` |
| **DeepSeek / ChatGPT 网页版及其他** | 手动导入 | — | 通过 `aghub import-file` 导入 `.md` / `.json` / `.jsonl` 对话记录 |

---

## 3 分钟本地体验（零配置试玩）

如果你只是想先看看效果，不需要服务器，在自己电脑上 3 分钟就能跑起来。

**环境要求**：Python 3.11+，以及包管理工具 [`uv`](https://docs.astral.sh/uv/)。

```bash
# 1. 克隆仓库并安装依赖
git clone https://github.com/SiIverAsh/agenthub.git
cd agenthub
uv sync --extra dev

# 2. 启动本地服务，并自动填充一个演示项目（paper_draft）
uv run aghub serve --host 127.0.0.1 --port 8765 --seed-demo
```

打开浏览器访问 **`http://127.0.0.1:8765`**，就能看到一个完整的跨主机示例仓库 `paper_draft`，可以先点点「演进树 / 归属树」、搜索、节点编辑和 Merge 合流试试手感。

### 顺便看看本机有哪些历史对话（完全只读，不联网）

另开一个终端，执行一次只读预扫：

```bash
uv run aghub scan --agents antigravity,codex,claude-code,dsh,copilot
```

它只会读取本机各 AI 助手的历史记录并在终端打印统计结果，告诉你：
- 扫描到了多少个项目、多少条会话；
- 本机脱敏规则识别并替换了多少条敏感信息（比如 API Key）。

整个过程不会修改任何历史文件，也不会上传任何数据。

---

## 正式上手：把你的多台电脑连起来

典型的多机架构非常轻量：找一台常开机的 Linux 服务器跑 AgentHub 服务端，其他每台电脑通过 SSH 隧道（或内网地址）连上来即可。

<div align="center">
  <img src="docs/assets/architecture-flow.gif" width="840" alt="AgentHub 跨主机双向数据流架构图" />
</div>

<details>
<summary>查看文本版架构图（Mermaid）</summary>

```mermaid
flowchart LR
    classDef client fill:#1e293b,stroke:#6366f1,stroke-width:1.5px,color:#e2e8f0
    classDef redact fill:#0f172a,stroke:#10b981,stroke-width:1.5px,color:#a7f3d0
    classDef outbox fill:#27272a,stroke:#f59e0b,stroke-dasharray:4 3,color:#fde68a
    classDef hub fill:#1e1b4b,stroke:#818cf8,stroke-width:2px,color:#e0e7ff
    classDef ui fill:#0c4a6e,stroke:#38bdf8,stroke-width:1.5px,color:#e0f2fe

    subgraph M1["💻 日常主力机（MacBook / Windows）"]
        A1["🤖 Antigravity / Copilot / Codex / Claude"]:::client
        R1["🛡️ Hook & 守护进程\n（本地只读扫描 + 自动脱敏）"]:::redact
        Q1["📦 离线队列 outbox"]:::outbox
        A1 --> R1
        R1 -. "断网暂存" .-> Q1
    end

    subgraph M2["🖥️ 算力服务器（Linux GPU / 工作站）"]
        A2["🤖 Claude Code / Codex / DeepSeek"]:::client
        R2["🛡️ Hook & 守护进程\n（本地只读扫描 + 自动脱敏）"]:::redact
        Q2["📦 离线队列 outbox"]:::outbox
        A2 --> R2
        R2 -. "断网暂存" .-> Q2
    end

    subgraph Hub["☁️ AgentHub 中心库（默认 127.0.0.1:8765）"]
        S["⚡ FastAPI 服务端\nSQLite FTS5 全文索引 + zlib 去重"]:::hub
        V["🌳 演进树 / 归属树 & Dirty Patch"]:::ui
        MCP["🔌 Web UI & Agent 侧边栏（MCP）"]:::ui
        S --- V
        S --- MCP
    end

    R1 -- "🔐 SSH 隧道 + Token 增量推送" --> S
    Q1 -. "连网自动补推" .-> S
    R2 -- "🔐 本地 / SSH 隧道增量推送" --> S
    Q2 -. "连网自动补推" .-> S
    MCP -. "🔍 跨机查询历史（原机离线也可查）" .-> A1
```

</details>

> **只想在单台电脑上用？** 也可以直接在本机运行 `aghub serve`，或者在 CLI/MCP 中加上 `--local-db` 参数直接读写本地 SQLite，连服务端进程都不用常驻。

### 第 1 步：启动或部署服务端

仓库自带了 `systemd` 服务模板和一键 SSH 部署脚本（[`deploy/deploy-systemd.sh`](deploy/deploy-systemd.sh)、[`deploy/agenthub.service`](deploy/agenthub.service)）。

前提：目标 Linux 服务器已安装 `uv`，且你本机可以 SSH 免密登录。

```bash
SSH_TARGET="user@your-server.example.com" \
SSH_PORT="22" \
REMOTE_BASE="/data/agenthub" \
./deploy/deploy-systemd.sh
```

部署脚本会自动帮你完成：
1. 打包上传源码并用 `uv sync --no-dev` 安装生产依赖；
2. 首次部署时，在 `/data/agenthub/.env` 自动生成一个随机的 Bearer Token（权限自动设为 `0600`）；
3. 注册并启动 `agenthub.service`（默认仅监听 `127.0.0.1:8765`，不直接暴露公网，限制最大内存 512M）；
4. 自动执行 `/api/health` 健康检查。

<details>
<summary>查看更多部署可选环境变量</summary>

- `AGENTHUB_PORT`：服务监听端口（默认 `8765`）
- `SERVICE_USER`：指定以某个非 root 用户运行 `systemd` 服务（如 `agenthub`）
- `UV_DEFAULT_INDEX`：自定义 PyPI 镜像源

</details>

**从自己电脑安全连接到服务端（支持自动 SSH 隧道）**：

只要本机已配置目标服务器的 SSH 免密登录（SSH Key 或 `~/.ssh/config` Host 别名），**不需要每次手动敲 `ssh -N -L`**：在下一步 `aghub init` 时加上 `--ssh` 参数，AgentHub 会在 CLI、MCP、Hook 和后台同步请求时**按需自动建立非交互式 SSH 隧道**，并支持安装系统级常驻自动重连守护服务。

（如果你想临时手动开一条端口转发隧道看一眼浏览器，也可以执行：`ssh -N -L 8765:127.0.0.1:8765 -p 22 user@your-server.example.com`，然后访问 `http://127.0.0.1:8765`；去服务器看一眼 `/data/agenthub/.env` 里的 `AGENTHUB_TOKEN`，下一步客户端配置会用到。）

### 第 2 步：在每台电脑初始化配置

在每一台需要同步会话的电脑上运行一次 `aghub init`，给这台机器起个好辨认的名字（`--host-id`），并填入 `--ssh` 目标（`user@host` 或 `~/.ssh/config` 里的别名）：

```bash
uv run aghub init \
  --server http://127.0.0.1:8765 \
  --host-id MacBook \
  --token "<你的 AGENTHUB_TOKEN>" \
  --ssh user@your-server.example.com
```

> 可选参数：如果服务器 SSH 端口不在 `~/.ssh/config` 中且不是默认 `22`，可加 `--ssh-port 2222`；如果远端 AgentHub 端口不是 `8765`，可加 `--ssh-remote-port 8765`；如需指定私钥可加 `--ssh-identity ~/.ssh/id_ed25519`。你也可以随时用 `uv run aghub tunnel status` / `up` / `down` 查看或手动控制隧道。

如果有一些私密目录**不希望自动同步**，可以顺手排除（可重复传入多个目录）：

```bash
uv run aghub init \
  --exclude-path ~/private_notes \
  --exclude-path ~/company_secrets
```

配置会保存在 `~/.config/agenthub/config.toml`（文件权限自动设为仅本人可读的 `0600`）。

### 第 3 步：扫描并同步历史对话

把这台电脑上现有的历史对话一次性同步上去：

```bash
# 同步每个 AI 助手最近 50 条会话，并把各项目当前的未提交代码差异（dirty patch）附到最新会话上
uv run aghub push --agents antigravity,codex,claude-code,dsh,copilot --include-dirty

# 如果想把全部历史会话一股脑全推上去，加上 --all
uv run aghub push --all --include-dirty

# 不放心？先加 --dry-run 预演一遍，看看会推多少条、脱敏了什么
uv run aghub push --all --dry-run
```

推送是**幂等**的：重复执行 `aghub push` 不会产生重复节点，只会增量更新有变化的会话。

### 第 4 步：一键安装插件，实现无感自动同步

手动推完历史记录后，装上插件就可以“忘了它的存在”：

```bash
# 自动探测本机安装了哪些 AI 助手，一键全部接线 + 安装后台定时同步守护进程
uv run aghub plugin install all
```

你也可以按需单独安装或卸载某一个目标（可选：`antigravity`、`claude-code`、`codex`、`copilot`、`dsh`、`sync-daemon`、`ssh-tunnel`、`all`）：

```bash
uv run aghub plugin install antigravity
uv run aghub plugin install ssh-tunnel
uv run aghub plugin uninstall codex
```

**安装后会自动发生什么？**
- **按需 + 常驻自动 SSH 隧道（配置了 `--ssh` 时）**：不仅 CLI / MCP / Hook 遇到端口未通会自动后台建连，`install all` 还会自动注册系统级常驻隧道守护服务（macOS `launchd` `KeepAlive` / Linux `systemd --user` `Restart=on-failure`），合盖休眠、切 Wi-Fi 后自动重连。
- **开新对话时（`SessionStart` 钩子）**：自动向服务端发送在线心跳；如果发现其他电脑对当前项目有更新的进展或未提交补丁，会轻轻提示你的 AI 助手。
- **结束对话时（`Stop` 钩子）**：在后台非阻塞地把刚刚的对话脱敏并推送上去（带 20 秒防抖，不拖慢界面）；连不上服务器就自动存进离线队列。
- **后台定时兜底（`sync-daemon`）**：每隔 180 秒（可用 `--interval` 自定义）静默同步一次各助手的增量对话、上报心跳并清空离线队列。

安装完后，建议跑一次体检命令确认全部绿灯：

```bash
uv run aghub plugin doctor
```

---

## 日常怎么用？三种打开方式

### 方式一：Web 界面 & Antigravity 侧边栏

- **浏览器访问**：打开 `http://127.0.0.1:8765`（需填写 Token 登录，如服务端开启了鉴权）。
- **Antigravity 内置面板**：装完 `antigravity` 插件后，左侧全局栏和右侧辅助栏都会出现 **AgentHub** 入口（也可让助手调用 `open_agenthub` 打开），不用切浏览器就能边写代码边翻跨机历史树。

在界面里你可以：
1. 在左上角切换项目，或在顶部做跨项目、跨主机的**中英文全文搜索**；
2. 切换 **「演进树」**（按时间与分支看演进关系）或 **「归属树」**（按电脑和助手看归属）；
3. 点选任意节点，高亮它的完整祖先脉络，在右侧详情面板查看**交接摘要、待办列表（Todos）、改动文件、Dirty Patch、脱敏对话原文**；
4. 直接在线编辑节点标题/状态/摘要，或把两条并行分支合流成一个 **Merge 节点**。

### 方式二：直接在 AI 助手里提问（MCP 工具）

装完插件后，你的 AI 助手就已经具备了查询和更新 AgentHub 的能力。你可以直接用自然语言跟它聊，例如：

- *“帮我查一下这个项目最近在实验室 Linux 机器上讨论了什么？”*
- *“搜一下之前哪次对话提到过 `attention mask` 的 bug，不管在哪台电脑上。”*
- *“看看节点 `S3` 的详情和它的未提交补丁，先给我总结改动，不要直接应用。”*
- *“把我们刚才讨论完的结论写到 `S5` 节点的摘要里，状态改成 done。”*

在 Agent 对话中提问跨主机历史时，右侧会实时联动弹出 AgentHub 侧边栏，边聊边查节点、Patch 与脱敏原文：

<div align="center">
  <img src="docs/assets/sidebar-demo.gif" width="840" alt="Agent 对话与 AgentHub 侧边栏插件联动演示" />
</div>

底层通过 Stdio MCP Server 暴露了 **9 个模型可见工具**：

| 分类 | 工具名 | 用途 |
| --- | --- | --- |
| 界面 | `open_agenthub` | 在 Antigravity 侧边栏 / 全局栏打开交互式会话树 UI |
| 只读查询 | `list_projects` | 列出所有已追踪的项目及主机/会话数量 |
| 只读查询 | `project_status` | 查看某项目的跨机速览（在线主机、活跃分支、最近会话、待处理补丁） |
| 只读查询 | `get_project_tree` | 获取项目的完整会话 DAG（节点、泳道、连线、分支） |
| 只读查询 | `inspect_node` | 查看单个节点详情（摘要、待办、文件、Dirty Patch 与对话节选，原主机离线也能看） |
| 只读查询 | `search_sessions` | 跨所有主机与助手做中英文全文检索（支持按项目/主机/助手筛选） |
| 写入整理 | `edit_node` | 修改节点的标题、交接摘要、状态、分支或待办清单 |
| 写入整理 | `create_merge_node` | 创建一个 Merge 里程碑节点，把多条分支上的会话合流 |
| 即时同步 | `sync_session` | 立即脱敏并推送指定的本地会话（断网时自动进离线队列） |

### 方式三：命令行（CLI）速查

所有操作都可以通过 `uv run aghub <子命令>`（或在激活虚拟环境后直接 `aghub <子命令>`）完成。

<div align="center">
  <img src="docs/assets/cli-demo.gif" width="800" alt="AgentHub CLI 命令行演示：status、tree 与 search" />
</div>

#### 日常查看与检索

```bash
# 查看当前目录对应项目的跨机状态（最近会话、在线主机、未提交补丁）
uv run aghub status

# 在终端里打印类 GitHub 的 ASCII 会话树
uv run aghub tree

# 跨主机、跨助手全文搜索
uv run aghub search "消融实验"
uv run aghub search "timeout" --agent claude-code --host Lab-4090
```

#### 整理节点与创建合流

```bash
# 编辑节点摘要、状态（done / running / paused / merged / archived）和待办
uv run aghub edit S3 \
  --status done \
  --summary "已完成消融结果核对，确认开启 RoPE 缩放更稳定" \
  --todo "补充 Table 3 误差棒"

# 将多条分支的节点合并为一个里程碑节点
uv run aghub merge \
  --parents S2,S3 \
  --branch main \
  --title "合并数据清洗与消融实验结论" \
  --summary "两条分支结论已对齐，准备进入论文撰写阶段"
```

#### 导入网页版对话文件（DeepSeek / ChatGPT 等）

支持 `.md`、`.markdown`、`.txt`、`.json`（含 ChatGPT / DeepSeek 导出的 `mapping` 树结构）和 `.jsonl`：

```bash
uv run aghub import-file ./deepseek_chat.md \
  --project ~/workspace/paper_draft \
  --agent deepseek \
  --branch exp/ablation
```

#### 离线队列与数据备份

```bash
# 检查并手动补推离线期间缓存的脱敏会话
uv run aghub flush-outbox --dry-run
uv run aghub flush-outbox

# 创建本地完整一致性备份（推荐 .tar.gz，包含 SQLite 索引 + blobs/ 里的对话原文与补丁）
uv run aghub backup ./agenthub-backup.tar.gz

# 立即执行加密备份到 Google Drive、查看状态与恢复指定日期快照
uv run aghub backup now --dry-run
uv run aghub backup now
uv run aghub backup status
uv run aghub backup restore --date 2026-12-09 --key-file ~/.config/agenthub/backup-private.key
```

---

## 你可能最关心的问题（原理与 FAQ）

### 1. 我的 API Key、密码和私钥会被上传吗？

**不会，默认经过两道自动脱敏关卡。**

在数据离开你的电脑之前（客户端 `redactor.py`），以及服务端入库之前，都会自动执行幂等脱敏，识别并替换以下敏感信息：
- 主流模型与云平台密钥：OpenAI、Anthropic、Google API Key、AWS Access Key、Stripe Key、Hugging Face Token；
- 代码托管与工具 Token：GitHub / GitLab / NPM / PyPI / Slack / AgentHub Token；
- 通用凭据：PEM 格式私钥（`BEGIN ... PRIVATE KEY`）、HTTP `Bearer` / `Basic` 认证头、JWT、内嵌账号密码的 URL，以及形如 `*_API_KEY=...`、`*_SECRET=...`、`*_TOKEN=...`、`PASSWORD=...` 的环境变量赋值。

此外：
- 你可以用 `aghub init --exclude-path <目录>` 将不想同步的私密目录彻底排除；
- 服务端默认只绑定 `127.0.0.1`，推荐通过 SSH 隧道 + Bearer Token 访问；
- 无论通过插件还是 MCP，AgentHub 都**不会**自动把远端节点的 `dirty_patch` 应用到你的本地代码，必须由你本人看过之后明确确认。

### 2. 两台电脑文件夹名字不一样，AgentHub 怎么知道它们是同一个项目？

AgentHub（`git_anchor.py`）会按以下优先级自动识别项目身份：

1. **Monorepo 子目录锚点**：如果当前子目录本身放了 `.agenthub-project` 文件，优先按它识别（方便把大仓库拆成多个独立子项目）；
2. **Git 远端地址（最常用）**：自动提取并标准化 `git remote`（无论是 SSH 还是 HTTPS、带不带端口、带不带 `.git` 后缀，都会归一成同一个 ID，如 `github:owner/paper_draft`）。**即使两台电脑本地目录名不同，或者其中一台是浅克隆（`--depth 1`），也能精准合并到同一棵树下**；
3. **非远端 Git 仓库 / 普通文件夹**：依次回退到仓库根目录的 `.agenthub-project` → Git 初始根提交（Root Commit）哈希 → 完整路径哈希。

如果是非 Git 的普通文件夹（比如笔记本目录、实验数据目录），有三种方式让跨主机项目对齐：

```bash
# 方式 A：在文件夹里生成一个 .agenthub-project 锚点文件，同步到各台机器
uv run aghub link ./my_notes --name vlm_notes

# 方式 B：直接把本机某个路径绑定到云端已有的项目树
uv run aghub bind /data/ablation_1127 --to vlm_notes

# 方式 C：如果历史原因已经拆成了两个云端项目，一键把它们合并（并保留永久别名）
uv run aghub merge-projects ablation_1127 --into vlm_notes
```

### 3. 没开 SSH 隧道或断网了，自动同步会报错卡住我的 AI 助手吗？

**不会。** 所有生命周期钩子（`hook`）和后台守护进程（`sync-daemon`）都采用 **fail-open** 设计：
- 服务端连不上时，不会报错打断对话，也不会阻塞界面；
- `Stop` 钩子触发的推送会把已经脱敏的会话暂存到本地 `~/.local/share/agenthub/outbox/`（仅本人可读）；
- 下次隧道连通后，后台同步或下一次推送会自动把队列补发出去，你也可以随时手动执行 `uv run aghub flush-outbox`。

### 4. 备份 `.tar.gz` 和 `.db` 有什么区别？

- `aghub backup backup.tar.gz`（**推荐**）：完整一致性备份，同时包含 SQLite 元数据/全文索引数据库和 `blobs/` 目录下的压缩对话原文与代码补丁；
- `aghub backup backup.db`：仅备份 SQLite 索引文件，不包含 `blobs/` 原文内容。

---

## 备份到 Google Drive

AgentHub 支持将服务端完整数据（一致性 SQLite 快照 `agenthub.db` + 对话原文与 Dirty Patch 目录 `blobs/`）经 zstd 流式压缩、非对称加密后自动备份到 Google Drive，并具备 MD5/大小校验、失败指数退避重试、同日覆盖去重、超期自动清理以及一键校验恢复能力。

> **安全警示：加密私钥（`aghub-bk-sec1:...`）只应保存在你本机离线位置（权限 `0600`），切勿上传到 Google Drive、切勿放到服务器上、切勿提交到 Git 仓库。一旦丢失私钥，所有已加密的历史备份将永久无法解密。**

### 1. 准备 Google 服务账号与共享文件夹

1. 在 Google Cloud Console 创建一个项目（或使用已有项目），启用 **Google Drive API**。
2. 在 **IAM & Admin → Service Accounts** 创建服务账号（如 `agenthub-backup`），无需授予项目级广泛权限。
3. 为该服务账号创建 JSON 密钥并下载，安全上传到服务器（例如 `/data/agenthub/secrets/gdrive-sa.json`），严格限制权限且不要放入备份目录或 Git 仓库：

   ```bash
   sudo mkdir -p /data/agenthub/secrets
   sudo chmod 700 /data/agenthub/secrets
   sudo chmod 600 /data/agenthub/secrets/gdrive-sa.json
   ```

4. 在 Google Drive 中新建一个专用文件夹（例如 `AgentHub-Backups`），点击「共享」并**只共享给该服务账号邮箱（`Editor` 权限）**。
   **切勿开启「知道链接的人均可查看」**。
   > **Google Workspace 重要提示**：Google Drive 限制 Service Account 在普通「我的云端硬盘（My Drive）」下的个人配额为 0 GB（上传文件会报 `storageQuotaExceeded`）。请将备份目录建在 **共享云端硬盘（Shared Drive）** 中，并把服务账号邮箱加为该共享云端硬盘的 **内容管理员（Content manager）**。
5. 从浏览器地址栏复制该文件夹 ID（`https://drive.google.com/drive/folders/<FOLDER_ID>` 中的 `<FOLDER_ID>`）。

### 2. 在本机生成加密密钥对

在你的个人电脑（而非服务器）运行 `aghub backup keygen`，把私钥保存在本机离线路径，并记录输出的公钥：

```bash
uv run aghub backup keygen --out-private ~/.config/agenthub/backup-private.key
```

命令会以 `0600` 权限写入私钥文件，并打印 `AGENTHUB_BACKUP_PUBLIC_KEY=aghub-bk-pub1:...`。
只需把这行**公钥**配置到服务器，服务端永远不接触私钥。

### 3. 配置服务端环境变量

在服务器 `/data/agenthub/.env` 中追加以下配置（确保 `.env` 权限为 `0600`）：

```bash
AGENTHUB_BACKUP_ENABLED=true
AGENTHUB_BACKUP_SCHEDULE=03:00
AGENTHUB_BACKUP_DRIVE_FOLDER_ID=<你的 Drive 文件夹 ID>
AGENTHUB_BACKUP_SA_KEY_PATH=/data/agenthub/secrets/gdrive-sa.json
AGENTHUB_BACKUP_RETENTION_DAYS=90
AGENTHUB_BACKUP_ENCRYPT=true
AGENTHUB_BACKUP_PUBLIC_KEY=aghub-bk-pub1:<你的公钥>
```

全部备份环境变量说明如下：

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENTHUB_BACKUP_ENABLED` | `false` | 定时备份总开关，显式设为 `true` 后 `systemd timer` 才会执行上传 |
| `AGENTHUB_BACKUP_SCHEDULE` | `03:00` | 每天触发时间（24 小时制 `HH:MM`，服务器本地时间） |
| `AGENTHUB_BACKUP_DRIVE_FOLDER_ID` | （必填） | Google Drive 备份根目录 ID（快照将按 `<YYYY-MM>/` 子目录存放） |
| `AGENTHUB_BACKUP_SA_KEY_PATH` | （二选一必填） | 服务账号 JSON 密钥文件路径（推荐，权限 `0600`） |
| `AGENTHUB_BACKUP_SA_KEY_JSON` | （二选一必填） | 服务账号 JSON 密钥原文（适合容器密钥注入，日志与 repr 自动脱敏） |
| `AGENTHUB_BACKUP_RETENTION_DAYS` | `90` | Drive 快照保留天数，每次备份成功后自动清理超期快照 |
| `AGENTHUB_BACKUP_ENCRYPT` | `true` | 是否启用非对称加密（强烈建议保持 `true`） |
| `AGENTHUB_BACKUP_PUBLIC_KEY` | （加密开启时必填） | X25519 加密公钥（兼容读取 `AGENTHUB_BACKUP_AGE_PUBLIC_KEY`） |
| `AGENTHUB_BACKUP_PRIVATE_KEY_PATH` | （恢复用） | 本地恢复时的私钥文件路径（也可通过 `--key-file` 指定） |
| `AGENTHUB_BACKUP_PRIVATE_KEY` | （恢复用） | 本地恢复时的私钥原文（仅建议临时注入，勿写入服务器 `.env`） |
| `AGENTHUB_BACKUP_TMP_DIR` | `<系统临时目录>/agenthub-backup` | 快照、压缩与加密中间目录（失败时保留至下次成功后自动清理） |
| `AGENTHUB_BACKUP_STATE_PATH` | `<AGENTHUB_DATA_DIR>/backup_state.json` | 备份状态与水位线 JSON 路径 |
| `AGENTHUB_DATA_DIR` | `~/.local/share/agenthub` | 复用现有数据目录配置（如设置了 `AGENTHUB_DB_PATH` 亦可兼容） |

### 4. 启用定时备份与手动验证

使用 [`deploy/deploy-systemd.sh`](deploy/deploy-systemd.sh) 部署时会自动安装并启用 [`deploy/agenthub-backup.service`](deploy/agenthub-backup.service) 与 [`deploy/agenthub-backup.timer`](deploy/agenthub-backup.timer)。
如需手动生成自定义时间或非 systemd 服务器的 `crontab` 配置，可运行：

```bash
# 输出 systemd service + timer 模板
uv run aghub backup schedule --format systemd --schedule 03:00

# 或输出 crontab 定时项
uv run aghub backup schedule --format cron --schedule 03:00
```

在服务器上建议按以下步骤先预演再正式触发一次：

```bash
# 1. 本地预演：验证一致性快照 + integrity_check + zstd 压缩 + 加密（不上传 Drive）
/data/agenthub/app/.venv/bin/aghub backup now --dry-run --data-dir /data/agenthub/data

# 2. 立即执行一次真实备份（读取 /data/agenthub/.env 中的环境变量）
set -a && source /data/agenthub/.env && set +a
/data/agenthub/app/.venv/bin/aghub backup now --data-dir /data/agenthub/data

# 3. 查看备份状态与最近一次文件 ID / MD5 / 校验结果
/data/agenthub/app/.venv/bin/aghub backup status --data-dir /data/agenthub/data

# 4. 查看 systemd 定时任务状态与 JSON 结构化日志
systemctl list-timers agenthub-backup.timer
journalctl -u agenthub-backup.service -n 50 --no-pager
```

### 5. 从 Google Drive 恢复快照

`aghub backup restore` 会自动查找指定日期最新的快照，下载后先校验 MD5 与文件大小，再解密、解压，并对恢复出的 `agenthub.db` 执行 `PRAGMA integrity_check`。
为防止破坏线上正在写入的数据库，命令**拒绝直接覆盖当前活跃的数据目录**，默认输出到新的本地目录（`./agenthub-restored-YYYYMMDD`）：

```bash
uv run aghub backup restore \
  --date 2026-12-09 \
  --key-file ~/.config/agenthub/backup-private.key \
  --out ./agenthub-restored-20261209
```

核对恢复目录内容无误后，如需替换生产服务器数据目录，**必须先停止 AgentHub 服务再切换**：

```bash
# 1. 停止服务端，确保无写入连接
sudo systemctl stop agenthub.service

# 2. 备份现有数据目录以防回滚需要
sudo mv /data/agenthub/data /data/agenthub/data.before-restore

# 3. 移入已校验通过的恢复目录并修正权限
sudo mv ./agenthub-restored-20261209 /data/agenthub/data
sudo chmod 700 /data/agenthub/data
# 如使用了专用用户（如 agenthub），同步修正属主：
# sudo chown -R agenthub:agenthub /data/agenthub/data

# 4. 重启服务并确认健康检查通过
sudo systemctl start agenthub.service
curl -fsS http://127.0.0.1:8765/api/health
```

### 6. 设计选型说明与演进思路

1. **为什么选用 `cryptography`（X25519 + 分块 AES-256-GCM）而不是 `age` CLI？**
   AgentHub 的部署脚本仅依赖 `uv`（不执行系统包安装），且跨 Linux/macOS/Windows 与 Python 3.11–3.14 运行。
   使用 PyCA `cryptography` 实现 X25519 非对称密钥协商 + HKDF-SHA256 + 64 KiB 分块 AES-256-GCM（逐块绑定文件头、序号与末块标记防截断和重排），既保持与 `age` 同等的「服务器仅放公钥、私钥只留本地」安全性与极低内存峰值，又消除外部二进制安装依赖。
2. **为什么采用独立 `systemd timer` 而不是 FastAPI 进程内定时任务？**
   `agenthub.service` 配置了 `MemoryMax=512M` 限制。
   将备份放在独立的 `Type=oneshot` 进程（搭配 `Nice=10`、`IOSchedulingClass=idle`、`Persistent=true`）可实现彻底的进程与内存隔离，即使网络抖动、压缩突发内存或备份异常退出，也绝不会阻塞或拖垮主链路会话同步与查询。
3. **为什么将状态文件放在 `<AGENTHUB_DATA_DIR>/backup_state.json`？**
   服务端在 systemd 下以 `/data/agenthub/data`（权限 `0700`）运行，专用系统用户未必具备 `~/.local/share` 写权限；放在数据目录同级路径可天然跟随 `--data-dir` 与多实例隔离，且快照打包时只纳入 `agenthub.db` 与 `blobs/`，不会把状态文件自身打进快照。
4. **未来数据量增长后，从全量改增量的切换点与演进方案**
   在 5 TB Workspace Drive 容量下，先到达瓶颈的是每晚打包上传耗时、服务器临时盘空间与出口带宽。
   当单份压缩归档超过约 **200–500 MB** 或单次备份耗时超过 **5 分钟** 时，可分两阶段演进：
   - **阶段一（优先）**：利用现有 `blobs/<xx>/<sha256>.zlib` 内容寻址且写后不可变的特性，每日仅全量快照体积较小的 `agenthub.db` + 引用清单 `manifest.json`，`blobs/` 改为按内容哈希增量同步到共享对象目录，再定期对超出保留期且无引用的孤儿 blob 做 GC。
   - **阶段二（DB 本体达 GB 级时）**：对 SQLite 引入 WAL 级连续复制（如 Litestream），或改为 GFS 分层保留（日/周/月）。

---

## 配置项与环境变量

客户端配置文件默认位于 `~/.config/agenthub/config.toml`（通过 `aghub init` 生成），所有字段都可以通过环境变量临时覆盖：

| 配置项（`config.toml`） | 对应环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| — | `AGENTHUB_CONFIG` | `~/.config/agenthub/config.toml` | 指定配置文件路径 |
| `server_url` | `AGENTHUB_SERVER` | `http://127.0.0.1:8765` | AgentHub 服务端地址 |
| `token` | `AGENTHUB_TOKEN` | （空） | Bearer 鉴权 Token（服务端启动时也可读取此环境变量） |
| `host_id` | `AGENTHUB_HOST_ID` | 当前主机名 | 该电脑在会话树中的显示名称（如 `MacBook`、`Lab-4090`） |
| `data_dir` | `AGENTHUB_DATA_DIR` | `~/.local/share/agenthub` | 数据目录（服务端数据库与客户端离线队列所在位置） |
| `exclude_paths` | `AGENTHUB_EXCLUDE_PATHS` | `[]` | 禁止自动同步的目录前缀（环境变量用逗号分隔） |
| `ssh.target` | `AGENTHUB_SSH_TARGET` | （空） | 自动 SSH 隧道目标（`user@host` 或 `~/.ssh/config` 别名） |
| `ssh.port` | `AGENTHUB_SSH_PORT` | （空，遵循 SSH 默认配置） | SSH 端口（留空则使用默认 22 或 `~/.ssh/config` 中的 `Port`） |
| `ssh.remote_host` | `AGENTHUB_SSH_REMOTE_HOST` | `127.0.0.1` | 远端服务器上 AgentHub 监听的地址 |
| `ssh.remote_port` | `AGENTHUB_SSH_REMOTE_PORT` | `8765` | 远端服务器上 AgentHub 监听的端口 |
| `ssh.identity_file` | `AGENTHUB_SSH_IDENTITY_FILE` | （空） | 可选 SSH 私钥路径（`-i`） |
| `ssh.auto_tunnel` | `AGENTHUB_SSH_AUTO_TUNNEL` | `true` | 请求本地端口未通时是否自动拉起后台 SSH 隧道 |

---

## 项目结构与本地开发

```text
agenthub/
├── src/agenthub/
│   ├── adapters/       # 各 AI 助手只读扫描器（Antigravity / Codex / Claude Code / DSH / 通用导入）
│   ├── backup/         # Google Drive 加密备份、校验、保留策略与恢复模块
│   ├── cli/            # `aghub` 命令行入口
│   ├── mcp/            # Stdio MCP Server 与打包好的侧边栏 MCP App HTML
│   ├── server/         # FastAPI REST API 与内置零依赖 Web UI
│   ├── storage/        # SQLite (WAL + FTS5) + 压缩去重归档存储
│   ├── git_anchor.py   # 跨机项目身份识别与 Dirty Patch 捕获
│   ├── redactor.py     # 端侧/服务端双重幂等脱敏引擎
│   ├── outbox.py       # 离线队列与防抖机制
│   ├── ssh_tunnel.py   # 非交互式按需/常驻 SSH 端口转发隧道管理
│   └── plugin_ops.py   # 全 Agent 插件安装/卸载/钩子/守护进程/体检
├── plugins/            # Antigravity / Claude Code / 共享 Skill 插件清单与脚本
├── ui/mcp-app/         # Antigravity 侧边栏 MCP App 前端源码与构建脚本
├── deploy/             # Linux systemd 服务模板与一键 SSH 部署脚本
└── tests/              # 单元测试与集成测试
```

### 运行测试

```bash
uv run pytest -v
```

### 重新构建 Antigravity 侧边栏 MCP App（修改前端 UI 后）

```bash
npm --prefix ui/mcp-app install
npm --prefix ui/mcp-app run build
```

---

## License

[MIT](LICENSE)
