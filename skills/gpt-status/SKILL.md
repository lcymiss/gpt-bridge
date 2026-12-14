---
name: gpt-status
description: Check the live execution status (queued, running, needs_auth, completed, failed) of a specific gpt-bridge task or all active tasks.
---

# /gpt-status

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py status` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" status [task_id] [--wait]
```
