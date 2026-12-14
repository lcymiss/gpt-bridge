---
name: gpt-review
description: Run independent dual-model cross-verification where Antigravity analyzes a problem first, GPT independently reviews it, and Antigravity compares both conclusions to highlight disagreements and errors.
---

# /gpt-review

Follow the shared core skill [gpt-bridge](../gpt-bridge/SKILL.md).

1. Complete Antigravity's own independent analysis first and save it to `<Artifact Directory>/scratch/ag-analysis.md`.
2. Send it to GPT for independent critique via `bridge.py review` (`BypassSandbox: true`):

```powershell
python "%USERPROFILE%/.gemini/config/skills/gpt-bridge/scripts/bridge.py" review --mode <codex|chat|work> --topic "<topic>" --analysis-file "<Artifact Directory>/scratch/ag-analysis.md"
```

3. Compare both conclusions objectively, explicitly list agreements, divergences, and verified corrections, and present a synthesized final answer.
