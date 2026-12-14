---
name: gpt-list
description: List GPT Chat and Codex sessions or tasks managed by gpt-bridge, with optional filtering by mode, project, or keyword.
---

# /gpt-list

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py list` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" list [--mode chat|work|codex] [--query "<keyword>"] [--tasks]
```
