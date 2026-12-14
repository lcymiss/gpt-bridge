---
name: gpt-open
description: Open a managed GPT Chat cloud conversation or Codex local session directly in ChatGPT Desktop.
---

# /gpt-open

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py open` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" open "<ref>"
```

- Uses `codex://threads/<thread_id>` for Codex sessions and `chatgpt-desktop.exe --app-uri-handler` (with browser fallback) for Chat sessions.
