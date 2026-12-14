---
name: gpt-bridge
description: >-
  Cross-agent collaboration bridge between Antigravity and ChatGPT Desktop (Chat
  cloud conversations, Work mode cloud tasks synced to Desktop/Web/Mobile, and
  local Codex sessions). Use whenever the user asks Antigravity to send a
  question/task to GPT or ChatGPT, use Chat/Work/Codex mode, create a new
  session, keep real chat bubbles/history, continue a previous GPT conversation,
  dispatch async GPT tasks without waiting, run dual-model cross-verification
  with GPT, open a GPT session in ChatGPT Desktop, or manage parallel GPT sessions.
---

# GPT Bridge (`gpt-bridge`)

Antigravity acts as the orchestrator and delegates tasks to **ChatGPT Desktop** via a unified local bridge supporting both **Chat cloud sessions** (`https://chatgpt.com/`, synced to Desktop/Web/Mobile) and **Codex local persistent sessions** (`codex exec` / `codex app-server` + `codex://threads/<id>`).

## Core Entry Point

All commands share one Python CLI (always run with `BypassSandbox: true` so it can access ChatGPT Desktop, `%USERPROFILE%\.codex`, local Chrome CDP, and network):

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" <subcommand> [options]
```

> For multiline, Chinese, Markdown, LaTeX, or code-heavy prompts, write the prompt to a UTF-8 file in `<Artifact Directory>/scratch/` first and pass `--prompt-file "<path>"` to avoid PowerShell quoting issues.

## Background Daemon & Persistent Chrome CDP

Before using `/gpt-send` (async tasks) or `/gpt-chat` (ChatGPT Web CDP), ensure the local `gpt-bridge` daemon is running (`bridge.py doctor` shows `Daemon: running=True`). If not running, start it once as a background daemon (`IsDaemon: true`, `BypassSandbox: true`):

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" daemon --with-browser
```

This keeps the persistent Chrome CDP window alive and executes queued async tasks concurrently in the background.

## Mode Selection & Routing Rules

| User Intent | Subcommand / Flags | Behavior |
|---|---|---|
| Cloud Chat (explain concepts, literature, general Q&A, Chat mode) | `chat --prompt-file <file>` | Explicitly ensures standard Chat mode (`聊天`/`Chat`), creates a persistent cloud conversation on `chatgpt.com`, verifies user bubble, waits for real DOM completion, saves `conversation_id` & URL to `sessions.db`, returns Markdown/LaTeX reply. |
| Cloud Work Mode (multi-step research, documents, Work / 工作 mode) | `work --prompt-file <file>` | Explicitly toggles ChatGPT Web into **Work / 工作** mode, creates a persistent cloud Work session synced to Desktop/Web/Mobile, verifies user bubble, waits for completion, and returns the reply. |
| Local Engineering / Codebase (Codex mode, inspect/debug project) | `codex --workdir "<dir>" --sandbox read-only --prompt-file <file>` | Creates a new persistent Codex local thread (inherits `~/.codex/config.toml` model/effort by default), returns real `thread_id`, `codex://threads/<id>`, and final reply. |
| Continue Previous Session | `continue "<task_id\|session_id\|keyword>" --prompt-file <file>` (or `--last --mode chat\|work\|codex`) | Appends a follow-up turn to the exact historical Chat, Work, or Codex session, preserving full context. If multiple titles match, stops and asks user to disambiguate. |
| Async / Fire-and-Forget Dispatch | `send --mode chat\|work\|codex --prompt-file <file>` | Spawns a detached background worker and immediately returns `task_id` so Antigravity can continue its own work. |
| Check Background Status / Fetch Result | `status [task_id]` / `result <task_id> [--wait]` | Inspects live status (`queued`, `running`, `needs_auth`, `completed`, `failed`) and fetches the saved reply. |
| List Managed Sessions | `list [--mode chat\|codex] [--query "<kw>"] [--tasks]` | Searches `sessions.db` by title, keyword, project, or task ID. |
| Open in ChatGPT Desktop | `open <ref> [--last]` | Opens Codex threads via `codex://threads/<thread_id>` or Chat threads via `chatgpt-desktop.exe --app-uri-handler`. |
| Dual-Model Cross-Verification | First write Antigravity's independent analysis, then run `review --mode <chat\|codex> --topic "<topic>" --analysis-file <file>` | Sends independent review prompt to GPT, then Antigravity compares both analyses and highlights disagreements/errors. |
| Parallel Multi-Session Dispatch | Call `send --mode <mode> ...` once per independent subtask, then wait/collect via `result <task_id> --wait` | Creates N independent sessions with isolated context, tracks each `task_id`, and aggregates all results. |
| Health Diagnostics | `doctor [--probe-chat]` | Checks Codex CLI, Desktop app, Chrome CDP, SQLite integrity, Skills, and MCP registration. |

## Built-In Browser Subagent Interop (Optional Fallback for Chat)

If the user explicitly prefers running a Chat session inside Antigravity's built-in Browser pane instead of the dedicated Chrome CDP window, delegate to the `browser` subagent to interact with `https://chatgpt.com/` and then persist the real conversation metadata into `sessions.db` with:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" record-chat --conversation-id "<uuid>" --url "https://chatgpt.com/c/<uuid>" --title "<title>" --reply-file "<reply.md>"
```

## Safety & Execution Rules

1. **Auth / Verification Pause**: If `bridge.py chat` exits with code `3` (`status=needs_auth`), **STOP immediately** and ask the user to complete login or human verification in the visible Chrome window opened by `gpt-bridge`, then resume. Never bypass login, CAPTCHA, or access controls.
2. **Read-Only by Default**: Codex runs with `--sandbox read-only` unless the user explicitly authorizes workspace edits (`--sandbox workspace-write`).
3. **No Paid API Switch / No Secret Access**: Always reuse existing local ChatGPT login (`~/.codex` / Chrome profile). Never read, copy, or print tokens, cookies, or API keys.
4. **No Infinite Recursion**: Never ask GPT to call Antigravity. `GPT_BRIDGE_DEPTH` enforces depth limit automatically.
5. **No Duplicate Sends on Failure**: Do not blindly pass `--allow-duplicate` after a failure; inspect `status` / `list` or the target chat first.
6. **Model Inheritance**: Omit `--model` and `--effort` unless the user explicitly specifies them, so local `~/.codex/config.toml` defaults apply.
