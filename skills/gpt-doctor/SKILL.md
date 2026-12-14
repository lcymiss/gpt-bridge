---
name: gpt-doctor
description: Run end-to-end diagnostics on gpt-bridge, checking Codex CLI, ChatGPT Desktop, Chrome CDP, SQLite session DB, installed skills, and MCP server registration.
---

# /gpt-doctor

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py doctor` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" doctor [--probe-chat] [--codex-doctor]
```
