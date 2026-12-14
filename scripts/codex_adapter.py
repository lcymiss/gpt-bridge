"""Codex local session adapter: Codex CLI (exec/resume/queue), App Server JSON-RPC, and deep links."""

from __future__ import annotations

import dataclasses
import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from common import child_env_with_guard, get_logger, load_settings, redact_secrets

logger = get_logger("gpt-bridge.codex")

_CODEX_HOME = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
_CONFIG_TOML = _CODEX_HOME / "config.toml"


@dataclasses.dataclass
class CodexRunResult:
    thread_id: str
    reply: str
    model: str
    effort: str
    sandbox: str
    backend: str
    desktop_deep_link: str
    exit_code: int = 0
    events_count: int = 0
    warnings: list[str] = dataclasses.field(default_factory=list)


def resolve_codex_exe() -> Path:
    """Locate codex.exe dynamically, resilient to ChatGPT Desktop MSIX updates."""
    # 1. CODEX_CLI_PATH in ~/.codex/config.toml (kept up to date by ChatGPT Desktop)
    if _CONFIG_TOML.exists():
        try:
            text = _CONFIG_TOML.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"CODEX_CLI_PATH\s*=\s*['\"]([^'\"]+)['\"]", text)
            if m:
                candidate = Path(m.group(1))
                if candidate.exists():
                    return candidate
        except OSError:
            pass

    # 2. WindowsApps MSIX directories (C: and D:)
    patterns = [
        r"C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe",
        r"D:\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe",
    ]
    matches: list[Path] = []
    for pat in patterns:
        for hit in glob.glob(pat):
            p = Path(hit)
            if p.exists():
                matches.append(p)
    if matches:
        matches.sort(key=lambda p: str(p).lower(), reverse=True)
        return matches[0]

    # 3. PATH
    which = shutil.which("codex")
    if which and Path(which).exists():
        return Path(which)

    # 4. Fallback: query AppxPackage via PowerShell
    try:
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-AppxPackage OpenAI.Codex | Select-Object -First 1).InstallLocation",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        loc = res.stdout.strip()
        if loc:
            candidate = Path(loc) / "app" / "resources" / "codex.exe"
            if candidate.exists():
                return candidate
    except Exception:
        pass

    raise FileNotFoundError(
        "Could not locate codex.exe. Ensure ChatGPT Desktop (OpenAI.Codex) or Codex CLI is installed."
    )


def read_local_codex_defaults() -> dict[str, str]:
    """Read ONLY non-sensitive default model & reasoning effort from ~/.codex/config.toml."""
    defaults = {"model": "", "effort": ""}
    if not _CONFIG_TOML.exists():
        return defaults
    try:
        for raw_line in _CONFIG_TOML.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if line.startswith("["):
                # Stop at first table header; top-level defaults come first
                break
            m_model = re.match(r'^model\s*=\s*["\']([^"\']+)["\']', line)
            if m_model:
                defaults["model"] = m_model.group(1)
            m_eff = re.match(r'^model_reasoning_effort\s*=\s*["\']([^"\']+)["\']', line)
            if m_eff:
                defaults["effort"] = m_eff.group(1)
    except OSError:
        pass
    return defaults


def get_codex_version(codex_exe: Path | None = None) -> str:
    exe = codex_exe or resolve_codex_exe()
    res = subprocess.run(
        [str(exe), "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    return (res.stdout or res.stderr).strip()


def get_codex_service_status() -> dict[str, Any]:
    """Check Codex CLI, background daemon, and desktop app-server process state."""
    info: dict[str, Any] = {
        "codex_exe": "",
        "version": "",
        "defaults": read_local_codex_defaults(),
        "daemon_running": False,
        "desktop_app_server_running": False,
        "codex_processes": [],
    }
    try:
        exe = resolve_codex_exe()
        info["codex_exe"] = str(exe)
        info["version"] = get_codex_version(exe)
    except Exception as exc:
        info["error"] = redact_secrets(str(exc))
        return info

    # Check running codex.exe processes via PowerShell CIM (without leaking any tokens)
    try:
        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='codex.exe'\" | "
            "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        out = res.stdout.strip()
        if out:
            parsed = json.loads(out)
            items = parsed if isinstance(parsed, list) else [parsed]
            for item in items:
                cmd = redact_secrets(str(item.get("CommandLine") or ""))
                pid = int(item.get("ProcessId") or 0)
                role = "other"
                if "app-server" in cmd:
                    role = "desktop-app-server"
                    info["desktop_app_server_running"] = True
                elif "exec-server" in cmd:
                    role = "exec-server"
                elif "--__codex-windows-mxc" in cmd:
                    role = "mxc-helper"
                info["codex_processes"].append({"pid": pid, "role": role})
    except Exception as exc:
        info["process_check_warning"] = redact_secrets(str(exc))

    # Check app-server daemon state dir
    daemon_pid_file = _CODEX_HOME / "app-server-daemon" / "app-server.pid"
    if daemon_pid_file.exists():
        info["daemon_running"] = True
    return info


def build_codex_deep_link(thread_id: str) -> str:
    return f"codex://threads/{thread_id}" if thread_id else "codex://threads/new"


def run_codex_exec(
    prompt: str,
    workdir: str | Path,
    *,
    thread_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    sandbox: str = "read-only",
    images: list[str] | None = None,
    ephemeral: bool = False,
    thread_source: str | None = None,
    timeout_seconds: int | None = None,
    on_thread_started: Callable[[str], None] | None = None,
) -> CodexRunResult:
    """Execute a new or resumed persistent Codex session via `codex exec --json`."""
    settings = load_settings()
    codex_cfg = settings.get("codex", {})
    codex_exe = resolve_codex_exe()
    defaults = read_local_codex_defaults()

    resolved_wd = Path(workdir).resolve()
    if not resolved_wd.exists():
        raise FileNotFoundError(f"Working directory not found: {resolved_wd}")

    eff_model = model or codex_cfg.get("default_model") or None
    eff_effort = effort or codex_cfg.get("default_effort") or None
    eff_sandbox = sandbox or codex_cfg.get("default_sandbox") or "read-only"
    eff_timeout = int(timeout_seconds or codex_cfg.get("timeout_seconds") or 300)

    fd, out_tmp_str = tempfile.mkstemp(prefix="gpt-bridge-codex-", suffix=".md")
    os.close(fd)
    out_tmp = Path(out_tmp_str)

    args: list[str] = [str(codex_exe), "exec"]
    if thread_id:
        args.append("resume")

    if eff_model:
        args.extend(["-m", eff_model])
    if eff_effort:
        args.extend(["-c", f'model_reasoning_effort="{eff_effort}"'])

    if codex_cfg.get("approval_policy", "never"):
        args.extend(["-c", f'approval_policy="{codex_cfg.get("approval_policy", "never")}"'])
    if codex_cfg.get("disable_node_repl", True):
        args.extend(["-c", "mcp_servers.node_repl.enabled=false"])
    if codex_cfg.get("disable_websockets", True):
        args.extend(["--disable", "responses_websockets", "--disable", "responses_websockets_v2"])

    if thread_id:
        args.extend(["-c", f'sandbox_mode="{eff_sandbox}"'])
    else:
        args.extend(["-s", eff_sandbox, "-C", str(resolved_wd)])

    if thread_source:
        args.extend(["--thread-source", thread_source])
    if codex_cfg.get("skip_git_repo_check", True):
        args.append("--skip-git-repo-check")
    if images:
        for img in images:
            img_path = Path(img).resolve()
            if not img_path.exists():
                raise FileNotFoundError(f"Image attachment not found: {img_path}")
            args.extend(["-i", str(img_path)])
    if ephemeral:
        args.append("--ephemeral")

    args.extend(["--json", "-o", str(out_tmp)])
    if thread_id:
        args.append(thread_id)
    args.append("-")

    logger.info(
        "Launching codex exec (resume=%s, sandbox=%s, workdir=%s)",
        bool(thread_id),
        eff_sandbox,
        resolved_wd,
    )

    proc = subprocess.Popen(
        args,
        cwd=str(resolved_wd),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=child_env_with_guard(),
    )

    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    # Feed UTF-8 prompt immediately and close stdin
    try:
        proc.stdin.write(prompt.encode("utf-8"))
        proc.stdin.flush()
    finally:
        proc.stdin.close()

    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        while True:
            chunk = proc.stderr.read(4096)  # type: ignore[union-attr]
            if not chunk:
                break
            stderr_chunks.append(chunk)

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    captured_thread_id = thread_id or ""
    assistant_messages: list[str] = []
    error_messages: list[str] = []
    warnings: list[str] = []
    events_count = 0
    start_time = time.monotonic()

    try:
        for raw_line in proc.stdout:
            if time.monotonic() - start_time > eff_timeout:
                proc.kill()
                raise TimeoutError(f"Codex exec timed out after {eff_timeout}s.")
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            events_count += 1
            ev_type = ev.get("type", "")
            if ev_type == "thread.started" and ev.get("thread_id"):
                captured_thread_id = str(ev["thread_id"])
                if on_thread_started:
                    try:
                        on_thread_started(captured_thread_id)
                    except Exception:
                        pass
            elif ev_type == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "agent_message" and item.get("text"):
                    assistant_messages.append(str(item["text"]))
            elif ev_type == "error" and ev.get("message"):
                msg = str(ev["message"])
                if "reconnecting" in msg.lower():
                    warnings.append(msg)
                else:
                    error_messages.append(msg)
            elif ev_type == "turn.failed":
                err = ev.get("error") or {}
                if err.get("message"):
                    error_messages.append(str(err["message"]))

        remaining = max(1.0, eff_timeout - (time.monotonic() - start_time))
        exit_code = proc.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        proc.kill()
        out_tmp.unlink(missing_ok=True)
        raise TimeoutError(f"Codex exec timed out after {eff_timeout}s.")
    finally:
        stderr_thread.join(timeout=5)

    stderr_text = redact_secrets(b"".join(stderr_chunks).decode("utf-8", errors="replace").strip())

    reply_text = ""
    if out_tmp.exists():
        try:
            reply_text = out_tmp.read_text(encoding="utf-8", errors="replace").strip()
        finally:
            out_tmp.unlink(missing_ok=True)
    if not reply_text and assistant_messages:
        reply_text = assistant_messages[-1].strip()

    if exit_code != 0:
        detail_parts = [f"Codex exited with code {exit_code}."]
        if error_messages:
            detail_parts.append("Events: " + "; ".join(redact_secrets(m) for m in error_messages))
        if stderr_text:
            detail_parts.append("Stderr: " + stderr_text[-1200:])
        raise RuntimeError("\n".join(detail_parts))

    return CodexRunResult(
        thread_id=captured_thread_id,
        reply=reply_text,
        model=eff_model or defaults.get("model") or "default",
        effort=eff_effort or defaults.get("effort") or "default",
        sandbox=eff_sandbox,
        backend="exec",
        desktop_deep_link=build_codex_deep_link(captured_thread_id),
        exit_code=exit_code,
        events_count=events_count,
        warnings=warnings,
    )


def queue_codex_message(
    thread_id: str,
    message: str,
    *,
    workdir: str | Path | None = None,
    resume: bool = True,
) -> dict[str, Any]:
    """Queue a follow-up message onto an existing Codex session via `codex queue`."""
    codex_exe = resolve_codex_exe()
    args = [str(codex_exe), "queue", "--thread", thread_id, "--message", message]
    if resume:
        args.append("--resume")
    if workdir:
        args.extend(["-C", str(Path(workdir).resolve())])
    res = subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=child_env_with_guard(),
        timeout=30,
    )
    return {
        "exit_code": res.returncode,
        "stdout": redact_secrets(res.stdout.strip()),
        "stderr": redact_secrets(res.stderr.strip()),
        "queued": res.returncode == 0,
    }


class CodexAppServerClient:
    """Official JSON-RPC 2.0 client for `codex app-server --listen stdio://`."""

    def __init__(self, workdir: str | Path | None = None) -> None:
        self.workdir = str(Path(workdir).resolve()) if workdir else os.getcwd()
        self.proc: subprocess.Popen[bytes] | None = None
        self._req_id = 0
        self._notifications: list[dict[str, Any]] = []

    def __enter__(self) -> "CodexAppServerClient":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def start(self) -> dict[str, Any]:
        settings = load_settings()
        codex_cfg = settings.get("codex", {})
        codex_exe = resolve_codex_exe()
        args = [str(codex_exe)]
        if codex_cfg.get("disable_websockets", True):
            args.extend(["--disable", "responses_websockets", "--disable", "responses_websockets_v2"])
        if codex_cfg.get("disable_node_repl", True):
            args.extend(["-c", "mcp_servers.node_repl.enabled=false"])
        args.extend(["app-server", "--listen", "stdio://"])

        self.proc = subprocess.Popen(
            args,
            cwd=self.workdir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env_with_guard(),
        )
        init_res = self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "gpt-bridge",
                    "title": "Antigravity GPT Bridge",
                    "version": "1.0.0",
                }
            },
            timeout=20,
        )
        self.notify("initialized", {})
        return init_res

    def close(self) -> None:
        if not self.proc:
            return
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        self.proc = None

    def _send(self, payload: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise RuntimeError("Codex app-server is not running.")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def _read_message(self, timeout: float = 30.0) -> dict[str, Any]:
        if not self.proc or not self.proc.stdout:
            raise RuntimeError("Codex app-server is not running.")
        result_box: list[bytes] = []

        def _reader() -> None:
            line = self.proc.stdout.readline()  # type: ignore[union-attr]
            result_box.append(line)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            raise TimeoutError(f"Timed out waiting for app-server response ({timeout}s).")
        if not result_box or not result_box[0]:
            stderr_preview = ""
            try:
                if self.proc.stderr:
                    stderr_preview = redact_secrets(
                        self.proc.stderr.read().decode("utf-8", errors="replace")[:800]
                    )
            except Exception:
                pass
            raise RuntimeError(f"Codex app-server closed stdout unexpectedly. {stderr_preview}")
        raw = result_box[0].decode("utf-8", errors="replace").strip()
        return json.loads(raw)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> Any:
        self._req_id += 1
        req_id = self._req_id
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"JSON-RPC request '{method}' timed out after {timeout}s.")
            msg = self._read_message(timeout=rem)
            if "id" in msg and msg["id"] == req_id:
                if "error" in msg and msg["error"] is not None:
                    raise RuntimeError(f"App Server error on '{method}': {msg['error']}")
                return msg.get("result")
            # Buffer server notifications for callers
            self._notifications.append(msg)

    def thread_list(self, limit: int = 20) -> Any:
        return self.request("thread/list", {"limit": limit}, timeout=15)

    def thread_read(self, thread_id: str, include_turns: bool = True) -> Any:
        return self.request(
            "thread/read",
            {"threadId": thread_id, "includeTurns": include_turns},
            timeout=15,
        )

    def run_turn(
        self,
        prompt: str,
        *,
        thread_id: str | None = None,
        workdir: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        sandbox: str = "read-only",
        timeout: float = 300.0,
    ) -> CodexRunResult:
        """Start or resume a thread and run a full turn over App Server JSON-RPC 2.0."""
        defaults = read_local_codex_defaults()
        cwd = str(Path(workdir or self.workdir).resolve())
        if thread_id:
            res = self.request("thread/resume", {"threadId": thread_id, "cwd": cwd}, timeout=20)
            active_thread_id = str((res or {}).get("thread", {}).get("id") or thread_id)
        else:
            start_params: dict[str, Any] = {
                "cwd": cwd,
                "approvalPolicy": "never",
                "sandbox": sandbox,
            }
            if model:
                start_params["model"] = model
            res = self.request("thread/start", start_params, timeout=20)
            active_thread_id = str(
                (res or {}).get("thread", {}).get("id")
                or (res or {}).get("threadId")
                or ""
            )

        turn_params: dict[str, Any] = {
            "threadId": active_thread_id,
            "input": [{"type": "text", "text": prompt}],
        }
        if model:
            turn_params["model"] = model
        if effort:
            turn_params["effort"] = effort
        self.request("turn/start", turn_params, timeout=30)

        deltas: list[str] = []
        final_text = ""
        events_count = 0
        deadline = time.monotonic() + timeout

        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"App Server turn timed out after {timeout}s.")
            if self._notifications:
                msg = self._notifications.pop(0)
            else:
                msg = self._read_message(timeout=rem)
            events_count += 1
            method = msg.get("method", "")
            params = msg.get("params") or {}
            if method == "item/agentMessage/delta":
                delta = params.get("delta") or ""
                if delta:
                    deltas.append(str(delta))
            elif method == "item/completed":
                item = params.get("item") or {}
                if item.get("type") == "agentMessage" and item.get("text"):
                    final_text = str(item["text"])
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                if turn.get("status") == "failed":
                    err = turn.get("error") or {}
                    raise RuntimeError(f"App Server turn failed: {err}")
                break

        reply = (final_text or "".join(deltas)).strip()
        return CodexRunResult(
            thread_id=active_thread_id,
            reply=reply,
            model=model or defaults.get("model") or "default",
            effort=effort or defaults.get("effort") or "default",
            sandbox=sandbox,
            backend="app-server",
            desktop_deep_link=build_codex_deep_link(active_thread_id),
            exit_code=0,
            events_count=events_count,
        )
