---
name: gpt-codex
description: Create a new persistent Codex local session in ChatGPT Desktop, run a coding or analysis task (read-only by default), and return the Thread ID, deep link, and reply.
---

# /gpt-codex

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py codex` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" codex --workdir "<project-dir>" --sandbox read-only --prompt-file "<utf8-prompt-file>"
```

- Default is `--sandbox read-only`; only use `--sandbox workspace-write` when the user explicitly authorizes file edits.
- Pass `--open-desktop` when the user wants the thread opened in ChatGPT Desktop (`codex://threads/<id>`).
