---
name: gpt-chat
description: Create a new ChatGPT cloud conversation (synced to Desktop, Web, and Mobile), send the user's message, preserve real chat bubbles, and return GPT's reply.
---

# /gpt-chat

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py chat` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" chat --prompt-file "<utf8-prompt-file>"
```

- Pass `--open-desktop` if the user wants it opened in ChatGPT Desktop immediately.
- If exit code is `3` (`needs_auth`), pause and ask the user to log in inside the visible Chrome window, then resume.
