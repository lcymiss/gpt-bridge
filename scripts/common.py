"""Shared utilities, config loading, logging, and safety guards for gpt-bridge."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_ROOT / "scripts"
CONFIG_PATH = SKILL_ROOT / "config" / "settings.json"
DATA_DIR = SKILL_ROOT / "data"
LOGS_DIR = SKILL_ROOT / "logs"
BACKUPS_DIR = SKILL_ROOT / "backups"

RECURSION_ENV_VAR = "GPT_BRIDGE_DEPTH"

_SENSITIVE_PATTERNS = [
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"(?i)(sk-[A-Za-z0-9]{16,})"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|cookie|password|authorization)\s*[:=]\s*)([^\s,;\"']+)"),
]


def ensure_utf8_stdio() -> None:
    """Ensure UTF-8 stdout/stderr on Windows PowerShell 5.1 and pipes."""
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def local_date_tag() -> str:
    return _dt.datetime.now().strftime("%Y%m%d")


def redact_secrets(text: str) -> str:
    """Scrub potential tokens/keys/cookies from diagnostic or error output."""
    if not text:
        return ""
    cleaned = text
    cleaned = _SENSITIVE_PATTERNS[0].sub(r"\1[REDACTED]", cleaned)
    cleaned = _SENSITIVE_PATTERNS[1].sub("[REDACTED_KEY]", cleaned)
    cleaned = _SENSITIVE_PATTERNS[2].sub(r"\1[REDACTED]", cleaned)
    return cleaned


def load_settings() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"Settings file not found: {CONFIG_PATH}")
    with CONFIG_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def resolve_skill_path(rel_or_abs: str) -> Path:
    p = Path(rel_or_abs)
    return p if p.is_absolute() else (SKILL_ROOT / p)


def get_logger(name: str = "gpt-bridge") -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    handler = logging.FileHandler(LOGS_DIR / "bridge.log", encoding="utf-8")
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger


def check_recursion_guard(settings: dict[str, Any] | None = None) -> None:
    """Prevent Antigravity <-> GPT infinite recursive invocation."""
    max_depth = 1
    if settings:
        max_depth = int(settings.get("safety", {}).get("max_recursion_depth", 1))
    raw = os.environ.get(RECURSION_ENV_VAR, "0").strip()
    try:
        depth = int(raw)
    except ValueError:
        depth = 0
    if depth >= max_depth:
        raise RuntimeError(
            f"Recursion guard triggered ({RECURSION_ENV_VAR}={depth} >= {max_depth}). "
            "Nested Antigravity <-> GPT Bridge calls are prohibited."
        )


def child_env_with_guard(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    try:
        current = int(env.get(RECURSION_ENV_VAR, "0").strip())
    except ValueError:
        current = 0
    env[RECURSION_ENV_VAR] = str(current + 1)
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def derive_title(prompt: str, explicit_title: str | None = None, max_len: int = 80) -> str:
    if explicit_title and explicit_title.strip():
        t = " ".join(explicit_title.strip().split())
        return t[:max_len]
    first_line = ""
    for line in prompt.splitlines():
        s = line.strip().lstrip("#>-* ").strip()
        if s:
            first_line = s
            break
    if not first_line:
        first_line = "Untitled GPT Session"
    if len(first_line) > max_len:
        return first_line[: max_len - 1] + "…"
    return first_line


def compute_idempotency_key(
    mode: str,
    prompt: str,
    session_ref: str | None = None,
    explicit_key: str | None = None,
) -> str:
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()
    payload = f"{mode}|{session_ref or 'NEW'}|{prompt}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def is_pid_alive(pid: int | None) -> bool:
    """Check whether a Windows process ID is still running."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            pass
    try:
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        return str(pid) in res.stdout
    except Exception:
        return False


def read_prompt_input(prompt: str | None, prompt_file: str | None) -> str:
    if prompt_file:
        p = Path(prompt_file)
        if not p.exists():
            raise FileNotFoundError(f"Prompt file not found: {prompt_file}")
        return p.read_text(encoding="utf-8")
    if prompt is not None:
        return prompt
    if not sys.stdin.isatty():
        data = sys.stdin.read()
        if data:
            return data
    raise ValueError("No prompt provided. Use --prompt, --prompt-file, or stdin.")


def write_result_file(task_id: str, content: str, settings: dict[str, Any]) -> Path:
    results_dir = resolve_skill_path(settings["storage"]["results_dir"])
    results_dir.mkdir(parents=True, exist_ok=True)
    out_path = results_dir / f"{task_id}.md"
    out_path.write_text(content, encoding="utf-8")
    return out_path
