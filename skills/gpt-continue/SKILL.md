---
name: gpt-continue
description: Continue a previous GPT Chat or Codex session by task ID, session ID, external ID, keyword, or most recent session, preserving full conversation context.
---

# /gpt-continue

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py continue` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" continue "<ref>" --prompt-file "<utf8-prompt-file>"
```

- Or use `--last --mode chat|work|codex` for the most recent conversation.
- If exit code is `4` (ambiguous title match), present the candidate list to the user and ask which session to continue instead of guessing.
