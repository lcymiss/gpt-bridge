---
name: gpt-ask
description: Send a question to GPT (Chat cloud mode or Codex local mode), wait for completion, and return the final reply to Antigravity.
---

# /gpt-ask

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

Run `bridge.py ask` with `BypassSandbox: true`:

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" ask --mode <chat|work|codex> --prompt-file "<utf8-prompt-file>"
```

- Choose `--mode codex` for local repository/code inspection (with `--workdir`), `--mode work` for ChatGPT Work mode tasks, and `--mode chat` for general cloud conversations.
