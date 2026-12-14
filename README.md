# gpt-bridge

Antigravity ↔ ChatGPT Desktop 跨 Agent 协作桥接系统（Windows 11），封装为 Antigravity 全局 Skill、12 个 `/gpt-*` 快捷命令与零依赖本地 stdio MCP Server。

Antigravity 作为主控 Agent，可通过自然语言或斜杠命令统一调度 **ChatGPT Chat 云端会话**、**ChatGPT Work 模式云端任务** 与 **ChatGPT Desktop Codex 本地会话**，实现自动新建持久化会话、完整保留用户与助手消息气泡、多轮历史续接、同步等待回复、后台异步派发、多会话隔离管理、崩溃恢复及桌面端直达打开。

## 核心特性

- **三模式统一调度（Chat / Work / Codex）**：
  - **Codex 本地会话（`codex_adapter.py`）**：动态定位 MSIX `OpenAI.Codex` 中的 `codex.exe`（自动适配桌面端更新），支持 `codex exec` / `codex exec resume --json`、`codex queue --resume`、官方 `codex app-server` JSON-RPC 2.0（`stdio://`）以及 `codex://threads/<id>` 桌面端深层链接。默认只读、默认继承本机 `~/.codex/config.toml` 模型与推理强度。
  - **Chat & Work 云端会话（`chat_adapter.py`）**：基于本机 Chrome + 独立持久化 Profile 的 CDP 自动化操作 `https://chatgpt.com/`，自动识别并切换网页端「聊天（Chat）」与「工作（Work）」分段开关（避免跨会话串扰），天然同步至 ChatGPT Desktop、Web 与移动端。完整保留中文、换行、Markdown 表格、LaTeX 公式与 CodeMirror 代码块，无固定延时，严格校验用户气泡出现与真实最终答复完成态（跳过折叠思考摘要）。
- **零额外重依赖**：基于 Python 3（仅需 `requests` 与 `websockets`）+ Windows PowerShell，无需 Playwright，无需切换付费 OpenAI API。
- **并发安全会话管理（`session_manager.py`）**：SQLite WAL 模式记录会话与任务元数据，支持任务号/会话 ID/关键词精准定位、同名消歧、`idempotency_key` 幂等防重与崩溃 PID 回收；默认不持久化敏感聊天正文。
- **异步后台守护进程（`bridge.py daemon`）**：支持 `/gpt-send` 立即返回 `task_id`、后台并发执行多会话任务及持久化 Chrome 登录态复用。
- **安全与隐私边界**：不读取/打印任何 Cookie、Token 或 API Key；遇到登录或人机验证自动暂停 (`needs_auth`) 交由用户亲自完成；内置 `GPT_BRIDGE_DEPTH` 防递归守卫；不修改 ChatGPT/Codex 内部数据库。

## 系统架构

```mermaid
flowchart TD
    User["用户 (自然语言 / /gpt-* 斜杠命令)"] --> AGY["Antigravity 主控 Agent"]
    AGY --> Skills["全局 Skill: gpt-bridge + 11 个 /gpt-* 路由 Skill"]
    AGY -.可选.-> MCP["本地 stdio MCP Server (mcp_server.py)"]
    Skills --> CLI["统一调度入口 (bridge.py)"]
    MCP --> CLI

    CLI --> Daemon["后台队列守护进程 (bridge.py daemon)"]
    CLI --> SM["SQLite WAL 会话与任务索引 (sessions.db)"]
    Daemon --> CodexA["Codex Adapter"]
    Daemon --> ChatA["Chat Adapter (Chrome CDP)"]
    CLI --> CodexA
    CLI --> ChatA
    CLI --> DeskA["Desktop Adapter"]

    CodexA --> CodexCLI["codex.exe (exec / resume / queue / app-server)"]
    ChatA --> WebGPT["https://chatgpt.com/ (云端同步)"]
    DeskA --> Desktop["ChatGPT Desktop (codex:// & AppUriHandler)"]
```

## 环境要求

- Windows 11
- Antigravity
- ChatGPT Desktop（Windows 应用商店版 `OpenAI.Codex`，已登录 ChatGPT 账号）
- Python 3.10+（已安装 `requests` 与 `websockets`：`pip install requests websockets`）
- Google Chrome 或 Microsoft Edge

## 快速安装

```powershell
# 克隆仓库
git clone https://github.com/<your-username>/gpt-bridge.git
cd gpt-bridge

# 安装全局 Skill 与 11 个 /gpt-* 快捷命令（加 -RegisterMcp 可同时注册本地 MCP Server）
powershell -ExecutionPolicy Bypass -File .\install.ps1 -RegisterMcp

# 运行全链路健康体检
python "$env:USERPROFILE\.gemini\config\skills\gpt-bridge\scripts\bridge.py" doctor
```

## 快捷命令体系

| 命令 | 功能 |
|---|---|
| `/gpt-chat` | 新建 Chat 云端会话并发送消息 |
| `/gpt-work` | 新建 ChatGPT Work（工作）模式云端会话并执行任务 |
| `/gpt-codex` | 新建 Codex 本地持久化会话（默认只读） |
| `/gpt-ask` | 发送问题，同步等待 GPT 回复并返回结果 |
| `/gpt-send` | 异步派发任务，立即返回 `task_id` |
| `/gpt-continue` | 续接指定历史会话并继承完整上下文 |
| `/gpt-list` | 查看由本系统管理的 GPT 会话与任务 |
| `/gpt-open` | 在 ChatGPT Desktop 打开指定会话 |
| `/gpt-status` | 查看任务实时状态（`queued` / `running` / `needs_auth` / `completed` / `failed`） |
| `/gpt-result` | 获取指定任务的最终回复 |
| `/gpt-review` | 让 GPT 独立复核 Antigravity 的分析结论 |
| `/gpt-doctor` | 检查整个桥接系统的运行状态 |

## 常用 CLI 示例

```powershell
# 启动后台异步队列守护进程与持久化 Chrome CDP（首次使用 Chat 模式时请在弹出的 Chrome 窗口登录一次 ChatGPT）
python "$env:USERPROFILE\.gemini\config\skills\gpt-bridge\scripts\bridge.py" daemon --with-browser

# 新建 Chat 云端会话
python "$env:USERPROFILE\.gemini\config\skills\gpt-bridge\scripts\bridge.py" chat --prompt "请解释快速傅里叶变换（FFT）的基本原理"

# 新建 Work（工作）模式云端会话
python "$env:USERPROFILE\.gemini\config\skills\gpt-bridge\scripts\bridge.py" work --prompt "帮我系统梳理快速傅里叶变换的工程实现要点"

# 新建 Codex 本地只读会话
python "$env:USERPROFILE\.gemini\config\skills\gpt-bridge\scripts\bridge.py" codex --workdir "." --sandbox read-only --prompt "只读检查当前项目代码结构"

# 续接历史会话并在桌面端打开
python "$env:USERPROFILE\.gemini\config\skills\gpt-bridge\scripts\bridge.py" continue "快速傅里叶变换" --prompt "请进一步推导蝶形运算流程"
python "$env:USERPROFILE\.gemini\config\skills\gpt-bridge\scripts\bridge.py" open "快速傅里叶变换"

# 异步派发并随后查询结果
python "$env:USERPROFILE\.gemini\config\skills\gpt-bridge\scripts\bridge.py" send --mode chat --prompt "梳理相关文献要点"
python "$env:USERPROFILE\.gemini\config\skills\gpt-bridge\scripts\bridge.py" result GPT-YYYYMMDD-001 --wait
```

## 目录结构

```text
gpt-bridge/
├── README.md
├── LICENSE
├── .gitignore
├── install.ps1                 # Windows 一键安装脚本
├── uninstall.ps1               # Windows 一键卸载脚本
├── config/
│   └── settings.json           # 非敏感默认配置
├── scripts/
│   ├── bridge.py               # 统一 CLI 入口与后台 daemon
│   ├── codex_adapter.py        # Codex CLI / App Server / Queue 适配器
│   ├── chat_adapter.py         # ChatGPT Web CDP 适配器
│   ├── desktop_adapter.py      # ChatGPT Desktop 深层链接与窗口适配器
│   ├── session_manager.py      # SQLite WAL 会话与任务索引
│   ├── result_collector.py     # 异步调度与结果回收
│   ├── doctor.py               # 全链路脱敏体检
│   ├── mcp_server.py           # 零依赖本地 stdio MCP Server
│   └── common.py               # 公共工具与防递归守卫
└── skills/
    ├── gpt-bridge/SKILL.md     # 主技能模板
    └── gpt-*/SKILL.md          # 11 个快捷命令路由模板
```

## 卸载与回滚

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
```

若安装时启用了 `-RegisterMcp`，从 `%USERPROFILE%\.gemini\config\mcp_config.json` 中移除 `gpt-bridge` 条目（或从 `backups\mcp_config.json.bak` 还原）即可。

## License

MIT
