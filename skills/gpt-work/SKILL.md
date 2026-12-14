---
name: gpt-work
description: Create a new ChatGPT Work mode cloud conversation (synced to Desktop, Web, and Mobile), switch to Work / 工作 mode, preserve real chat bubbles, and return GPT's reply.
---

# /gpt-work

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py work` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" work --prompt-file "<utf8-prompt-file>"
```

- Explicitly toggles ChatGPT Web into **Work / 工作** mode before sending (and ensures subsequent `/gpt-chat` calls switch back to standard Chat mode).
- Pass `--open-desktop` to open the conversation in ChatGPT Desktop after completion.
- If exit code is `3` (`needs_auth`), pause and ask the user to log in inside the visible Chrome window, then resume.
