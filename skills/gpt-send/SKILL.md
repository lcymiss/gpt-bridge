---
name: gpt-send
description: Dispatch a task to GPT asynchronously without waiting for the answer, immediately returning a task ID so Antigravity can continue other work.
---

# /gpt-send

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py send` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" send --mode <chat|work|codex> --prompt-file "<utf8-prompt-file>"
```

- Immediately report the returned `task_id` and continue Antigravity's main task without blocking.
- Use `/gpt-status` or `/gpt-result` later to check progress and retrieve the reply.
