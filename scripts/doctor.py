"""Health checks and diagnostics for gpt-bridge (redacted, never leaks credentials)."""

from __future__ import annotations

import json
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

from chat_adapter import check_chat_login_ready, find_browser_exe, get_cdp_status
from codex_adapter import get_codex_service_status, resolve_codex_exe
from common import SKILL_ROOT, load_settings, redact_secrets
from desktop_adapter import get_desktop_status
from result_collector import get_daemon_pid
from session_manager import SessionManager

EXPECTED_SLASH_SKILLS = [
    "gpt-bridge",
    "gpt-chat",
    "gpt-work",
    "gpt-codex",
    "gpt-ask",
    "gpt-send",
    "gpt-continue",
    "gpt-list",
    "gpt-open",
    "gpt-status",
    "gpt-result",
    "gpt-review",
    "gpt-doctor",
]


def _run_codex_doctor_summary() -> dict[str, Any]:
    try:
        exe = resolve_codex_exe()
        res = subprocess.run(
            [str(exe), "doctor", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        raw = res.stdout.strip()
        if raw:
            parsed = json.loads(raw)
            return {
                "ok": True,
                "summary": parsed.get("summary") or parsed.get("counts") or {},
                "exit_code": res.returncode,
            }
        return {"ok": res.returncode == 0, "exit_code": res.returncode}
    except Exception as exc:
        return {"ok": False, "error": redact_secrets(str(exc))}


def run_doctor(probe_chat: bool = False, include_codex_doctor: bool = False) -> dict[str, Any]:
    settings = load_settings()
    sm = SessionManager()
    reconciled = sm.reconcile_stale_tasks()

    report: dict[str, Any] = {
        "bridge_version": settings.get("version", "1.0.0"),
        "skill_root": str(SKILL_ROOT),
        "runtime": {
            "os": platform.platform(),
            "python": sys.version.split()[0],
            "python_executable": sys.executable,
        },
        "codex": get_codex_service_status(),
        "desktop": get_desktop_status(),
        "bridge_daemon": {"running": get_daemon_pid() > 0, "pid": get_daemon_pid()},
        "chat_cdp": get_cdp_status(settings),
        "database": sm.check_integrity(),
        "reconciled_stale_tasks": reconciled,
    }

    try:
        report["runtime"]["browser_exe"] = str(find_browser_exe(settings.get("chat", {}).get("chrome_path")))
    except Exception as exc:
        report["runtime"]["browser_exe_error"] = str(exc)

    if probe_chat:
        try:
            report["chat_login_probe"] = check_chat_login_ready()
        except Exception as exc:
            report["chat_login_probe"] = {"error": redact_secrets(str(exc))}

    if include_codex_doctor:
        report["codex_doctor"] = _run_codex_doctor_summary()

    # Check Antigravity global skills and MCP registration
    skills_dir = SKILL_ROOT.parent
    installed_skills = [
        name for name in EXPECTED_SLASH_SKILLS if (skills_dir / name / "SKILL.md").exists()
    ]
    missing_skills = [name for name in EXPECTED_SLASH_SKILLS if name not in installed_skills]
    report["skills"] = {
        "installed_count": len(installed_skills),
        "expected_count": len(EXPECTED_SLASH_SKILLS),
        "missing": missing_skills,
    }

    mcp_cfg_path = skills_dir.parent / "mcp_config.json"
    mcp_registered = False
    if mcp_cfg_path.exists():
        try:
            data = json.loads(mcp_cfg_path.read_text(encoding="utf-8") or "{}")
            mcp_registered = "gpt-bridge" in (data.get("mcpServers") or {})
        except Exception:
            pass
    report["mcp"] = {
        "config_path": str(mcp_cfg_path),
        "registered": mcp_registered,
    }

    # Overall verdict
    issues: list[str] = []
    if not report["codex"].get("codex_exe"):
        issues.append("codex.exe not found")
    if not report["desktop"].get("installed"):
        issues.append("ChatGPT Desktop (OpenAI.Codex) not detected")
    if report["database"].get("integrity") != "ok":
        issues.append("SQLite integrity check failed")
    if missing_skills:
        issues.append(f"Missing skills: {', '.join(missing_skills)}")
    report["healthy"] = len(issues) == 0
    report["issues"] = issues
    return report


def format_doctor_text(report: dict[str, Any]) -> str:
    lines = [
        f"=== GPT Bridge Doctor v{report['bridge_version']} ===",
        f"Overall: {'HEALTHY' if report['healthy'] else 'DEGRADED'}",
        f"Python:  {report['runtime'].get('python')} ({report['runtime'].get('python_executable')})",
        f"Browser: {report['runtime'].get('browser_exe') or report['runtime'].get('browser_exe_error')}",
        "",
        "[Codex Adapter]",
        f"  codex.exe: {report['codex'].get('codex_exe') or 'NOT FOUND'}",
        f"  version:   {report['codex'].get('version') or 'unknown'}",
        f"  defaults:  model={report['codex'].get('defaults', {}).get('model') or '(config)'}, effort={report['codex'].get('defaults', {}).get('effort') or '(config)'}",
        f"  desktop app-server running: {report['codex'].get('desktop_app_server_running')}",
        f"  background daemon running:  {report['codex'].get('daemon_running')}",
        "",
        "[ChatGPT Desktop]",
        f"  installed: {report['desktop'].get('installed')} (v{report['desktop'].get('version')})",
        f"  running:   {report['desktop'].get('running')} (window='{report['desktop'].get('main_window_title')}')",
        f"  codex:// registered: {report['desktop'].get('codex_protocol_registered')}",
        f"  app alias: {report['desktop'].get('app_alias_path') or 'not in PATH'}",
        "",
        "[Chat Cloud Adapter (CDP)]",
        f"  endpoint:  {report['chat_cdp'].get('cdp_endpoint')} (reachable={report['chat_cdp'].get('reachable')})",
        f"  profile:   {report['chat_cdp'].get('profile_dir')}",
        f"  chatgpt tabs: {len(report['chat_cdp'].get('chatgpt_tabs') or [])}",
    ]
    if "chat_login_probe" in report:
        probe = report["chat_login_probe"]
        lines.append(
            f"  login probe: needs_auth={probe.get('needs_auth')} has_composer={probe.get('has_composer')} url={probe.get('href', '')}"
        )
    lines.extend(
        [
            "",
            "[Session Store & Skills]",
            f"  Daemon:    running={report['bridge_daemon'].get('running')} (pid={report['bridge_daemon'].get('pid')})",
            f"  SQLite:    {report['database'].get('integrity')} ({report['database'].get('sessions_count')} sessions, {report['database'].get('tasks_count')} tasks, {report['database'].get('active_tasks_count')} active)",
            f"  Skills:    {report['skills'].get('installed_count')}/{report['skills'].get('expected_count')} installed"
            + (f" (missing: {', '.join(report['skills']['missing'])})" if report["skills"]["missing"] else ""),
            f"  MCP:       registered={report['mcp'].get('registered')}",
        ]
    )
    if report["issues"]:
        lines.append("")
        lines.append("Issues: " + "; ".join(report["issues"]))
    return "\n".join(lines)
