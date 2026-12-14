"""Async worker dispatcher, result collector, and cross-review prompt builder."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from common import DATA_DIR, LOGS_DIR, SCRIPTS_DIR, child_env_with_guard, get_logger, is_pid_alive
from session_manager import SessionManager

logger = get_logger("gpt-bridge.collector")
DAEMON_PID_FILE = DATA_DIR / "daemon.pid"


def get_daemon_pid() -> int:
    if not DAEMON_PID_FILE.exists():
        return 0
    try:
        pid = int(DAEMON_PID_FILE.read_text(encoding="utf-8").strip())
        if is_pid_alive(pid):
            return pid
    except Exception:
        pass
    return 0


def enqueue_async_job(task_id: str, job_payload: dict[str, Any], sm: SessionManager) -> dict[str, Any]:
    """Queue an async task for the running bridge daemon, or spawn a direct worker if no daemon is active."""
    jobs_dir = LOGS_DIR / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    job_file = jobs_dir / f"{task_id}.json"
    job_file.write_text(json.dumps(job_payload, ensure_ascii=False), encoding="utf-8")

    daemon_pid = get_daemon_pid()
    if daemon_pid > 0:
        sm.update_task(task_id, status="queued", worker_pid=daemon_pid)
        logger.info("Queued task %s for running bridge daemon PID=%d", task_id, daemon_pid)
        return {"dispatch_mode": "daemon", "worker_pid": daemon_pid, "status": "queued"}

    pid = spawn_async_worker(task_id, job_payload, sm, existing_job_file=job_file)
    return {"dispatch_mode": "direct_worker", "worker_pid": pid, "status": "running"}


def spawn_async_worker(
    task_id: str,
    job_payload: dict[str, Any],
    sm: SessionManager,
    *,
    existing_job_file: Path | None = None,
) -> int:
    """Spawn a detached background Python worker to execute a bridge task asynchronously."""
    if existing_job_file is None:
        jobs_dir = LOGS_DIR / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        job_file = jobs_dir / f"{task_id}.json"
        job_file.write_text(json.dumps(job_payload, ensure_ascii=False), encoding="utf-8")
    else:
        job_file = existing_job_file

    bridge_py = SCRIPTS_DIR / "bridge.py"
    args = [sys.executable, str(bridge_py), "_worker", "--task-id", task_id, "--job-file", str(job_file)]

    creationflags = 0
    if os.name == "nt":
        creationflags = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        )

    # Note: Do NOT increment GPT_BRIDGE_DEPTH for our own internal worker process;
    # recursion guard applies only when invoking external Codex / browser subprocesses.
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    worker_log = LOGS_DIR / f"worker-{task_id}.log"
    with worker_log.open("ab") as log_fh:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            env=env,
            creationflags=creationflags,
        )

    sm.update_task(task_id, status="running", worker_pid=proc.pid)
    logger.info("Spawned async worker PID=%d for task %s", proc.pid, task_id)
    return proc.pid


def wait_for_task(
    sm: SessionManager,
    task_id: str,
    *,
    timeout_seconds: float = 300.0,
    poll_interval: float = 1.0,
) -> dict[str, Any]:
    """Wait for an async task to reach a terminal state without arbitrary fixed sleep."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        task = sm.get_task(task_id, reconcile=True)
        if not task:
            raise KeyError(f"Task not found: {task_id}")
        if task["status"] in ("completed", "failed", "cancelled", "needs_auth"):
            return task
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for task {task_id} (last status={task['status']}).")
        time.sleep(poll_interval)


def read_task_result(task: dict[str, Any]) -> dict[str, Any]:
    """Load the saved final reply text for a completed task."""
    reply = ""
    result_path = task.get("result_path") or ""
    if result_path:
        p = Path(result_path)
        if p.exists():
            reply = p.read_text(encoding="utf-8", errors="replace")
    return {
        "task_id": task["task_id"],
        "session_id": task["session_id"],
        "mode": task["mode"],
        "status": task["status"],
        "title": task.get("title", ""),
        "external_id": task.get("external_id", ""),
        "conversation_url": task.get("conversation_url", ""),
        "desktop_deep_link": task.get("desktop_deep_link", ""),
        "result_path": result_path,
        "screenshot_path": task.get("screenshot_path", ""),
        "error_message": task.get("error_message", ""),
        "reply": reply,
    }


def build_review_prompt(topic: str, antigravity_analysis: str, extra_instructions: str = "") -> str:
    """Build an independent peer-review prompt for dual-model cross-verification."""
    parts = [
        "请你作为独立审查者，对以下问题和已有分析进行客观、严格的独立核查。",
        "要求：",
        "1. 先给出你自己的独立判断与关键推理，不要盲从已有结论；",
        "2. 明确指出已有分析中正确之处、遗漏点、隐藏假设以及可能存在的事实/逻辑/代码错误；",
        "3. 如果存在分歧，给出可验证的依据和修正建议；",
        "4. 不要调用 Antigravity 或任何递归代理工具。",
        "",
        f"## 待审查主题\n{topic.strip()}",
        "",
        f"## 已有分析（供交叉核对）\n{antigravity_analysis.strip()}",
    ]
    if extra_instructions.strip():
        parts.extend(["", f"## 补充要求\n{extra_instructions.strip()}"])
    return "\n".join(parts)
