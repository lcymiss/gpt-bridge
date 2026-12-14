---
name: gpt-result
description: Retrieve the final reply, session link, and metadata for a completed (or optionally waited) gpt-bridge task.
---

# /gpt-result

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py result` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" result "<task_id>" [--wait]
```
