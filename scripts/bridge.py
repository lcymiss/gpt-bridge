"""Unified CLI entry point for gpt-bridge (Codex local + Chat cloud + Desktop + Session DB)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

# Ensure sibling modules resolve cleanly regardless of cwd
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from chat_adapter import NeedsAuthError, ensure_cdp_browser, run_chat_cdp
from codex_adapter import (
    CodexAppServerClient,
    build_codex_deep_link,
    queue_codex_message,
    read_local_codex_defaults,
    run_codex_exec,
)
from common import (
    check_recursion_guard,
    compute_idempotency_key,
    derive_title,
    ensure_utf8_stdio,
    get_logger,
    load_settings,
    read_prompt_input,
    redact_secrets,
    resolve_skill_path,
    write_result_file,
)
from desktop_adapter import (
    capture_desktop_window_screenshot,
    open_chat_conversation,
    open_codex_thread,
)
from doctor import format_doctor_text, run_doctor
from result_collector import (
    DAEMON_PID_FILE,
    build_review_prompt,
    enqueue_async_job,
    get_daemon_pid,
    read_task_result,
    wait_for_task,
)
from session_manager import AmbiguousSessionError, DuplicateTaskError, SessionManager

logger = get_logger("gpt-bridge.cli")


def _emit(payload: Any, as_json: bool, text_formatter: Any = None) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif text_formatter:
        print(text_formatter(payload))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def _format_task_summary(data: dict[str, Any]) -> str:
    lines = [
        f"TASK_ID:    {data.get('task_id', '')}",
        f"SESSION_ID: {data.get('session_id', '')}",
        f"MODE:       {data.get('mode', '')}",
        f"STATUS:     {data.get('status', '')}",
    ]
    if data.get("external_id"):
        label = "THREAD_ID" if data.get("mode") == "codex" else "CONVERSATION_ID"
        lines.append(f"{label}: {data['external_id']}")
    if data.get("conversation_url"):
        lines.append(f"URL:        {data['conversation_url']}")
    if data.get("desktop_deep_link"):
        lines.append(f"DEEP_LINK:  {data['desktop_deep_link']}")
    if data.get("result_path"):
        lines.append(f"RESULT:     {data['result_path']}")
    if data.get("screenshot_path"):
        lines.append(f"SCREENSHOT: {data['screenshot_path']}")
    if data.get("error_message"):
        lines.append(f"ERROR:      {data['error_message']}")
    if data.get("reply"):
        lines.append("---")
        lines.append(data["reply"])
    return "\n".join(lines)


def _execute_codex_task(
    sm: SessionManager,
    settings: dict[str, Any],
    task_id: str,
    session: dict[str, Any],
    *,
    prompt: str,
    workdir: str,
    sandbox: str,
    model: str | None,
    effort: str | None,
    images: list[str] | None,
    backend: str,
    thread_source: str | None,
    open_desktop: bool,
) -> dict[str, Any]:
    existing_thread_id = session.get("external_id") or None
    sm.update_task(task_id, status="running", worker_pid=os.getpid())

    def _on_thread(tid: str) -> None:
        sm.update_session(
            session["session_id"],
            external_id=tid,
            desktop_deep_link=build_codex_deep_link(tid),
        )

    try:
        if backend == "app-server":
            with CodexAppServerClient(workdir=workdir) as client:
                res = client.run_turn(
                    prompt,
                    thread_id=existing_thread_id,
                    workdir=workdir,
                    model=model,
                    effort=effort,
                    sandbox=sandbox,
                    timeout=float(settings.get("codex", {}).get("timeout_seconds", 300)),
                )
        else:
            res = run_codex_exec(
                prompt,
                workdir,
                thread_id=existing_thread_id,
                model=model,
                effort=effort,
                sandbox=sandbox,
                images=images,
                thread_source=thread_source,
                on_thread_started=_on_thread,
            )

        out_path = write_result_file(task_id, res.reply, settings)
        sm.update_session(
            session["session_id"],
            external_id=res.thread_id,
            model=res.model,
            effort=res.effort,
            sandbox=res.sandbox,
            desktop_deep_link=res.desktop_deep_link,
        )
        sm.increment_turn_count(session["session_id"], task_id)
        updated = sm.update_task(
            task_id,
            status="completed",
            model=res.model,
            effort=res.effort,
            sandbox=res.sandbox,
            result_path=str(out_path),
            worker_pid=0,
            meta={"backend": res.backend, "events_count": res.events_count, "warnings": res.warnings},
        )
        assert updated is not None
        if open_desktop and res.thread_id:
            open_codex_thread(res.thread_id)
        return read_task_result(updated)
    except Exception as exc:
        err_msg = redact_secrets(str(exc))
        sm.update_task(task_id, status="failed", error_message=err_msg, worker_pid=0)
        raise


def _execute_chat_task(
    sm: SessionManager,
    settings: dict[str, Any],
    task_id: str,
    session: dict[str, Any],
    *,
    prompt: str,
    web_mode: str = "chat",
    attachments: list[str] | None,
    take_screenshot: bool,
    open_desktop: bool,
    timeout_seconds: int | None,
) -> dict[str, Any]:
    sm.update_task(task_id, status="running", worker_pid=os.getpid())
    shot_path: Path | None = None
    if take_screenshot:
        shot_dir = resolve_skill_path(settings["storage"].get("screenshots_dir", "logs/screenshots"))
        shot_path = shot_dir / f"{task_id}.png"

    try:
        res = run_chat_cdp(
            prompt,
            web_mode=web_mode,
            conversation_id=session.get("external_id") or None,
            conversation_url=session.get("conversation_url") or None,
            attachments=attachments,
            screenshot_path=shot_path,
            timeout_seconds=timeout_seconds,
        )
        out_path = write_result_file(task_id, res.reply, settings)
        new_title = session["title"]
        if res.title and (not new_title or new_title == "Untitled GPT Session"):
            new_title = res.title[:80]
        sm.update_session(
            session["session_id"],
            external_id=res.conversation_id,
            conversation_url=res.conversation_url,
            title=new_title,
        )
        sm.increment_turn_count(session["session_id"], task_id)
        updated = sm.update_task(
            task_id,
            status="completed",
            result_path=str(out_path),
            screenshot_path=res.screenshot_path,
            worker_pid=0,
            meta={
                "user_bubble_verified": res.user_bubble_verified,
                "turn_count": res.turn_count,
                "web_mode": res.web_mode,
            },
        )
        assert updated is not None
        if open_desktop and res.conversation_url:
            open_chat_conversation(res.conversation_url, prefer_desktop=True)
        return read_task_result(updated)
    except NeedsAuthError as exc:
        err_msg = redact_secrets(str(exc))
        sm.update_task(task_id, status="needs_auth", error_message=err_msg, worker_pid=0)
        raise
    except Exception as exc:
        err_msg = redact_secrets(str(exc))
        sm.update_task(task_id, status="failed", error_message=err_msg, worker_pid=0)
        raise


def _handle_new_codex(args: argparse.Namespace, sm: SessionManager, settings: dict[str, Any]) -> int:
    check_recursion_guard(settings)
    prompt = read_prompt_input(args.prompt, args.prompt_file)
    workdir = str(Path(args.workdir or os.getcwd()).resolve())
    sandbox = args.sandbox or settings.get("codex", {}).get("default_sandbox", "read-only")
    defaults = read_local_codex_defaults()
    title = derive_title(prompt, args.title, int(settings["storage"].get("max_title_length", 80)))
    idem_key = compute_idempotency_key("codex", prompt, session_ref=None, explicit_key=args.idempotency_key)

    session = sm.create_session(
        mode="codex",
        title=title,
        project=workdir,
        model=args.model or defaults.get("model") or "",
        effort=args.effort or defaults.get("effort") or "",
        sandbox=sandbox,
    )
    try:
        task = sm.create_task(
            session_id=session["session_id"],
            mode="codex",
            title=title,
            status="queued",
            idempotency_key=idem_key,
            allow_duplicate=args.allow_duplicate,
            model=args.model or defaults.get("model") or "",
            effort=args.effort or defaults.get("effort") or "",
            sandbox=sandbox,
            project=workdir,
        )
    except DuplicateTaskError as exc:
        # Clean up unused empty session shell
        sm.update_session(session["session_id"], archived=1)
        _emit({"error": str(exc), "existing_task": exc.existing_task}, args.json)
        return 2

    if args.async_mode:
        job = {
            "mode": "codex",
            "session_id": session["session_id"],
            "prompt": prompt,
            "workdir": workdir,
            "sandbox": sandbox,
            "model": args.model,
            "effort": args.effort,
            "images": args.image or [],
            "backend": args.backend or settings.get("codex", {}).get("default_backend", "exec"),
            "thread_source": args.thread_source,
            "open_desktop": bool(args.open_desktop),
        }
        dispatch = enqueue_async_job(task["task_id"], job, sm)
        out = sm.get_task(task["task_id"], reconcile=False) or task
        out["worker_pid"] = dispatch["worker_pid"]
        out["dispatch_mode"] = dispatch["dispatch_mode"]
        _emit(out, args.json, _format_task_summary)
        return 0

    result = _execute_codex_task(
        sm,
        settings,
        task["task_id"],
        session,
        prompt=prompt,
        workdir=workdir,
        sandbox=sandbox,
        model=args.model,
        effort=args.effort,
        images=args.image or [],
        backend=args.backend or settings.get("codex", {}).get("default_backend", "exec"),
        thread_source=args.thread_source,
        open_desktop=bool(args.open_desktop),
    )
    _emit(result, args.json, _format_task_summary)
    return 0


def _handle_new_chat(
    args: argparse.Namespace,
    sm: SessionManager,
    settings: dict[str, Any],
    *,
    web_mode: str = "chat",
) -> int:
    check_recursion_guard(settings)
    prompt = read_prompt_input(args.prompt, args.prompt_file)
    title = derive_title(prompt, args.title, int(settings["storage"].get("max_title_length", 80)))
    project = str(Path(args.project).resolve()) if getattr(args, "project", None) else ""
    idem_key = compute_idempotency_key(web_mode, prompt, session_ref=None, explicit_key=args.idempotency_key)

    session = sm.create_session(mode=web_mode, title=title, project=project)
    try:
        task = sm.create_task(
            session_id=session["session_id"],
            mode=web_mode,
            title=title,
            status="queued",
            idempotency_key=idem_key,
            allow_duplicate=args.allow_duplicate,
            project=project,
        )
    except DuplicateTaskError as exc:
        sm.update_session(session["session_id"], archived=1)
        _emit({"error": str(exc), "existing_task": exc.existing_task}, args.json)
        return 2

    if args.async_mode:
        job = {
            "mode": web_mode,
            "session_id": session["session_id"],
            "prompt": prompt,
            "attachments": args.attachments or [],
            "screenshot": bool(args.screenshot),
            "open_desktop": bool(args.open_desktop),
            "timeout_seconds": args.timeout,
        }
        dispatch = enqueue_async_job(task["task_id"], job, sm)
        out = sm.get_task(task["task_id"], reconcile=False) or task
        out["worker_pid"] = dispatch["worker_pid"]
        out["dispatch_mode"] = dispatch["dispatch_mode"]
        _emit(out, args.json, _format_task_summary)
        return 0

    try:
        result = _execute_chat_task(
            sm,
            settings,
            task["task_id"],
            session,
            prompt=prompt,
            web_mode=web_mode,
            attachments=args.attachments or [],
            take_screenshot=bool(args.screenshot),
            open_desktop=bool(args.open_desktop),
            timeout_seconds=args.timeout,
        )
        _emit(result, args.json, _format_task_summary)
        return 0
    except NeedsAuthError as exc:
        _emit(
            {
                "task_id": task["task_id"],
                "session_id": session["session_id"],
                "mode": web_mode,
                "status": "needs_auth",
                "error_message": str(exc),
                "url": exc.url,
            },
            args.json,
            _format_task_summary,
        )
        return 3


def _handle_continue(args: argparse.Namespace, sm: SessionManager, settings: dict[str, Any]) -> int:
    check_recursion_guard(settings)
    prompt = read_prompt_input(args.prompt, args.prompt_file)
    try:
        session = sm.resolve_session(
            args.ref,
            mode=args.mode,
            project=args.project,
            use_last=bool(args.last),
        )
    except AmbiguousSessionError as exc:
        _emit({"error": str(exc), "candidates": exc.matches}, args.json)
        return 4

    mode = session["mode"]
    if not session.get("external_id"):
        raise RuntimeError(
            f"Session {session['session_id']} has no persisted external_id yet (may have failed before creation)."
        )

    title = derive_title(prompt, args.title or f"Continue: {session['title']}", 80)
    idem_key = compute_idempotency_key(
        mode, prompt, session_ref=session["session_id"], explicit_key=args.idempotency_key
    )
    try:
        task = sm.create_task(
            session_id=session["session_id"],
            parent_task_id=session.get("last_task_id", ""),
            mode=mode,
            title=title,
            status="queued",
            idempotency_key=idem_key,
            allow_duplicate=args.allow_duplicate,
            model=args.model or session.get("model", ""),
            effort=args.effort or session.get("effort", ""),
            sandbox=args.sandbox or session.get("sandbox", "read-only"),
            project=session.get("project", ""),
        )
    except DuplicateTaskError as exc:
        _emit({"error": str(exc), "existing_task": exc.existing_task}, args.json)
        return 2

    if args.async_mode:
        job: dict[str, Any] = {
            "mode": mode,
            "session_id": session["session_id"],
            "prompt": prompt,
            "open_desktop": bool(args.open_desktop),
        }
        if mode == "codex":
            job.update(
                {
                    "workdir": args.workdir or session.get("project") or os.getcwd(),
                    "sandbox": args.sandbox or session.get("sandbox") or "read-only",
                    "model": args.model,
                    "effort": args.effort,
                    "images": args.image or [],
                    "backend": args.backend or settings.get("codex", {}).get("default_backend", "exec"),
                    "thread_source": None,
                }
            )
        else:
            job.update(
                {
                    "attachments": args.attachments or [],
                    "screenshot": bool(args.screenshot),
                    "timeout_seconds": args.timeout,
                }
            )
        dispatch = enqueue_async_job(task["task_id"], job, sm)
        out = sm.get_task(task["task_id"], reconcile=False) or task
        out["worker_pid"] = dispatch["worker_pid"]
        out["dispatch_mode"] = dispatch["dispatch_mode"]
        _emit(out, args.json, _format_task_summary)
        return 0

    if mode == "codex":
        result = _execute_codex_task(
            sm,
            settings,
            task["task_id"],
            session,
            prompt=prompt,
            workdir=args.workdir or session.get("project") or os.getcwd(),
            sandbox=args.sandbox or session.get("sandbox") or "read-only",
            model=args.model,
            effort=args.effort,
            images=args.image or [],
            backend=args.backend or settings.get("codex", {}).get("default_backend", "exec"),
            thread_source=None,
            open_desktop=bool(args.open_desktop),
        )
        _emit(result, args.json, _format_task_summary)
        return 0

    try:
        result = _execute_chat_task(
            sm,
            settings,
            task["task_id"],
            session,
            prompt=prompt,
            web_mode=mode,
            attachments=args.attachments or [],
            take_screenshot=bool(args.screenshot),
            open_desktop=bool(args.open_desktop),
            timeout_seconds=args.timeout,
        )
        _emit(result, args.json, _format_task_summary)
        return 0
    except NeedsAuthError as exc:
        _emit(
            {
                "task_id": task["task_id"],
                "session_id": session["session_id"],
                "mode": mode,
                "status": "needs_auth",
                "error_message": str(exc),
                "url": exc.url,
            },
            args.json,
            _format_task_summary,
        )
        return 3


def _handle_daemon(args: argparse.Namespace, sm: SessionManager, settings: dict[str, Any]) -> int:
    """Long-running local bridge daemon that executes queued async tasks and optionally keeps Chrome CDP alive."""
    import concurrent.futures
    import signal
    import time
    from common import LOGS_DIR

    DAEMON_PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    DAEMON_PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    logger.info("gpt-bridge daemon started (PID=%d, with_browser=%s)", os.getpid(), args.with_browser)

    if args.with_browser:
        try:
            cdp_status = ensure_cdp_browser(settings)
            print(f"CDP browser ready at {cdp_status['cdp_endpoint']}", flush=True)
        except Exception as exc:
            print(f"WARNING: Could not pre-launch Chrome CDP: {redact_secrets(str(exc))}", flush=True)

    stop_flag = False

    def _on_signal(signum: int, frame: Any) -> None:
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    jobs_dir = LOGS_DIR / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    active_ids: set[str] = set()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(2, int(args.max_workers)))

    def _run_job(tid: str, jfile: Path) -> None:
        try:
            job = json.loads(jfile.read_text(encoding="utf-8"))
            sess = sm.get_session(job["session_id"])
            if not sess:
                raise RuntimeError(f"Session not found for task {tid}")
            if job["mode"] == "codex":
                _execute_codex_task(
                    sm,
                    settings,
                    tid,
                    sess,
                    prompt=job["prompt"],
                    workdir=job["workdir"],
                    sandbox=job.get("sandbox", "read-only"),
                    model=job.get("model"),
                    effort=job.get("effort"),
                    images=job.get("images") or [],
                    backend=job.get("backend", "exec"),
                    thread_source=job.get("thread_source"),
                    open_desktop=bool(job.get("open_desktop", False)),
                )
            else:
                _execute_chat_task(
                    sm,
                    settings,
                    tid,
                    sess,
                    prompt=job["prompt"],
                    web_mode=job.get("mode", "chat"),
                    attachments=job.get("attachments") or [],
                    take_screenshot=bool(job.get("screenshot", False)),
                    open_desktop=bool(job.get("open_desktop", False)),
                    timeout_seconds=job.get("timeout_seconds"),
                )
            print(f"[daemon] completed {tid}", flush=True)
        except Exception as exc:
            logger.exception("Daemon job failed for %s: %s", tid, redact_secrets(str(exc)))
            print(f"[daemon] failed {tid}: {redact_secrets(str(exc))}", flush=True)
        finally:
            try:
                jfile.unlink(missing_ok=True)
            except OSError:
                pass
            active_ids.discard(tid)

    print(f"gpt-bridge daemon listening (PID={os.getpid()})", flush=True)
    try:
        while not stop_flag:
            queued = sm.list_tasks(status="queued", limit=20, reconcile=False)
            for t in queued:
                tid = t["task_id"]
                if tid in active_ids:
                    continue
                jfile = jobs_dir / f"{tid}.json"
                if not jfile.exists():
                    continue
                active_ids.add(tid)
                sm.update_task(tid, status="running", worker_pid=os.getpid())
                print(f"[daemon] dispatched {tid} ({t['mode']})", flush=True)
                pool.submit(_run_job, tid, jfile)
            time.sleep(0.4)
    finally:
        pool.shutdown(wait=False)
        try:
            DAEMON_PID_FILE.unlink(missing_ok=True)
        except OSError:
            pass
    return 0


def _handle_worker(args: argparse.Namespace, sm: SessionManager, settings: dict[str, Any]) -> int:
    job_path = Path(args.job_file)
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
        session = sm.get_session(job["session_id"])
        if not session:
            raise RuntimeError(f"Session not found for worker task {args.task_id}")
        if job["mode"] == "codex":
            _execute_codex_task(
                sm,
                settings,
                args.task_id,
                session,
                prompt=job["prompt"],
                workdir=job["workdir"],
                sandbox=job.get("sandbox", "read-only"),
                model=job.get("model"),
                effort=job.get("effort"),
                images=job.get("images") or [],
                backend=job.get("backend", "exec"),
                thread_source=job.get("thread_source"),
                open_desktop=bool(job.get("open_desktop", False)),
            )
        else:
            _execute_chat_task(
                sm,
                settings,
                args.task_id,
                session,
                prompt=job["prompt"],
                web_mode=job.get("mode", "chat"),
                attachments=job.get("attachments") or [],
                take_screenshot=bool(job.get("screenshot", False)),
                open_desktop=bool(job.get("open_desktop", False)),
                timeout_seconds=job.get("timeout_seconds"),
            )
        return 0
    except Exception as exc:
        logger.exception("Async worker failed for %s: %s", args.task_id, redact_secrets(str(exc)))
        return 1
    finally:
        # Remove transient prompt payload file once worker finishes
        try:
            job_path.unlink(missing_ok=True)
        except OSError:
            pass


def _handle_list(args: argparse.Namespace, sm: SessionManager) -> int:
    if args.tasks:
        items = sm.list_tasks(mode=args.mode, status=args.status, limit=args.limit)
        if args.json:
            _emit(items, True)
        else:
            if not items:
                print("No tasks found.")
            for t in items:
                print(
                    f"{t['task_id']}  [{t['mode']:5s}] [{t['status']:10s}]  "
                    f"ext={(t.get('external_id') or '-')[:16]:16s}  {t['title']}"
                )
        return 0

    items = sm.list_sessions(mode=args.mode, project=args.project, query=args.query, limit=args.limit)
    if args.json:
        _emit(items, True)
    else:
        if not items:
            print("No sessions found.")
        for s in items:
            print(
                f"{s.get('last_task_id') or s['session_id'][:12]:16s}  [{s['mode']:5s}]  "
                f"turns={s.get('turn_count', 0):<2d}  ext={(s.get('external_id') or '-')[:18]:18s}  {s['title']}"
            )
    return 0


def _handle_open(args: argparse.Namespace, sm: SessionManager) -> int:
    session = sm.resolve_session(args.ref, mode=args.mode, use_last=bool(args.last))
    if session["mode"] == "codex":
        res = open_codex_thread(session.get("external_id") or None)
    else:
        url = session.get("conversation_url") or (
            f"https://chatgpt.com/c/{session['external_id']}" if session.get("external_id") else "https://chatgpt.com/"
        )
        res = open_chat_conversation(url, prefer_desktop=(not args.browser))

    if args.screenshot_desktop:
        import time

        time.sleep(2.0)
        res["desktop_screenshot"] = capture_desktop_window_screenshot(args.screenshot_desktop)

    res["session"] = {
        "session_id": session["session_id"],
        "mode": session["mode"],
        "external_id": session.get("external_id", ""),
        "title": session.get("title", ""),
    }
    _emit(res, args.json)
    return 0 if res.get("opened") else 1


def _handle_status(args: argparse.Namespace, sm: SessionManager) -> int:
    if args.task_id:
        if args.wait:
            task = wait_for_task(sm, args.task_id, timeout_seconds=float(args.timeout or 300))
        else:
            task = sm.get_task(args.task_id, reconcile=True)
            if not task:
                raise KeyError(f"Task not found: {args.task_id}")
        _emit(task, args.json, _format_task_summary)
        return 0
    tasks = sm.list_tasks(status=args.filter_status, limit=args.limit, reconcile=True)
    _emit(tasks, args.json)
    return 0


def _handle_result(args: argparse.Namespace, sm: SessionManager) -> int:
    if args.wait:
        task = wait_for_task(sm, args.task_id, timeout_seconds=float(args.timeout or 300))
    else:
        task = sm.get_task(args.task_id, reconcile=True)
        if not task:
            raise KeyError(f"Task not found: {args.task_id}")
    res = read_task_result(task)
    _emit(res, args.json, _format_task_summary)
    return 0 if task["status"] == "completed" else 1


def _handle_record_chat(args: argparse.Namespace, sm: SessionManager, settings: dict[str, Any]) -> int:
    """Record a cloud Chat conversation handled via Antigravity's built-in browser subagent."""
    reply = ""
    if args.reply_file:
        reply = Path(args.reply_file).read_text(encoding="utf-8")
    elif args.reply is not None:
        reply = args.reply

    if args.session_ref:
        session = sm.resolve_session(args.session_ref, mode="chat")
    else:
        existing = sm.list_sessions(mode="chat", query=args.conversation_id, limit=5)
        match = next((s for s in existing if s.get("external_id") == args.conversation_id), None)
        if match:
            session = match
        else:
            session = sm.create_session(
                mode="chat",
                title=derive_title(args.title or "ChatGPT Web Session"),
                external_id=args.conversation_id,
                conversation_url=args.url or f"https://chatgpt.com/c/{args.conversation_id}",
            )

    task = sm.create_task(
        session_id=session["session_id"],
        parent_task_id=session.get("last_task_id", ""),
        mode="chat",
        title=args.title or session["title"],
        status="completed",
        allow_duplicate=True,
    )
    out_path = write_result_file(task["task_id"], reply, settings)
    sm.update_session(
        session["session_id"],
        external_id=args.conversation_id,
        conversation_url=args.url or f"https://chatgpt.com/c/{args.conversation_id}",
    )
    sm.increment_turn_count(session["session_id"], task["task_id"])
    updated = sm.update_task(
        task["task_id"],
        status="completed",
        result_path=str(out_path),
        screenshot_path=args.screenshot_path or "",
        meta={"engine": "browser_agent"},
    )
    assert updated is not None
    _emit(read_task_result(updated), args.json, _format_task_summary)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gpt-bridge", description="Antigravity <-> ChatGPT Desktop Bridge CLI")
    p.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    sub = p.add_subparsers(dest="command", required=True)

    # chat
    p_chat = sub.add_parser("chat", help="Create a new ChatGPT cloud conversation and send a message")
    p_chat.add_argument("--prompt", help="Prompt text")
    p_chat.add_argument("--prompt-file", help="Path to UTF-8 prompt file")
    p_chat.add_argument("--title", help="Optional session title")
    p_chat.add_argument("--project", help="Optional associated project path")
    p_chat.add_argument("--attachments", nargs="*", help="Optional file/image/PDF paths to attach")
    p_chat.add_argument("--async", dest="async_mode", action="store_true", help="Send asynchronously and return task_id immediately")
    p_chat.add_argument("--screenshot", action="store_true", help="Capture page screenshot after reply completes")
    p_chat.add_argument("--open-desktop", action="store_true", help="Open conversation in ChatGPT Desktop after completion")
    p_chat.add_argument("--timeout", type=int, default=300, help="Max wait seconds")
    p_chat.add_argument("--idempotency-key", help="Optional deduplication key")
    p_chat.add_argument("--allow-duplicate", action="store_true", help="Bypass duplicate idempotency check")

    # work (ChatGPT Work cloud mode)
    p_work = sub.add_parser("work", help="Create a new ChatGPT Work cloud conversation and send a message")
    p_work.add_argument("--prompt", help="Prompt text")
    p_work.add_argument("--prompt-file", help="Path to UTF-8 prompt file")
    p_work.add_argument("--title", help="Optional session title")
    p_work.add_argument("--project", help="Optional associated project path")
    p_work.add_argument("--attachments", nargs="*", help="Optional file/image/PDF paths to attach")
    p_work.add_argument("--async", dest="async_mode", action="store_true", help="Send asynchronously and return task_id immediately")
    p_work.add_argument("--screenshot", action="store_true", help="Capture page screenshot after reply completes")
    p_work.add_argument("--open-desktop", action="store_true", help="Open conversation in ChatGPT Desktop after completion")
    p_work.add_argument("--timeout", type=int, default=600, help="Max wait seconds (Work tasks may run longer)")
    p_work.add_argument("--idempotency-key", help="Optional deduplication key")
    p_work.add_argument("--allow-duplicate", action="store_true", help="Bypass duplicate idempotency check")

    # codex
    p_codex = sub.add_parser("codex", help="Create a new Codex local persistent session and execute a task")
    p_codex.add_argument("--prompt", help="Prompt text")
    p_codex.add_argument("--prompt-file", help="Path to UTF-8 prompt file")
    p_codex.add_argument("--title", help="Optional session title")
    p_codex.add_argument("--workdir", "-C", help="Working directory (defaults to cwd)")
    p_codex.add_argument("--sandbox", choices=["read-only", "workspace-write", "danger-full-access"], default="read-only")
    p_codex.add_argument("--model", "-m", help="Explicit model override (default inherits ~/.codex/config.toml)")
    p_codex.add_argument("--effort", help="Explicit reasoning effort override (low|medium|high|xhigh|ultra)")
    p_codex.add_argument("--image", "-i", action="append", help="Optional image attachment(s)")
    p_codex.add_argument("--backend", choices=["exec", "app-server"], default="exec")
    p_codex.add_argument("--thread-source", help="Optional Codex --thread-source value")
    p_codex.add_argument("--async", dest="async_mode", action="store_true", help="Run asynchronously in background")
    p_codex.add_argument("--open-desktop", action="store_true", help="Open thread in ChatGPT Desktop after completion")
    p_codex.add_argument("--idempotency-key", help="Optional deduplication key")
    p_codex.add_argument("--allow-duplicate", action="store_true")

    # ask (sync wrapper)
    p_ask = sub.add_parser("ask", help="Send a prompt synchronously and return GPT's reply")
    p_ask.add_argument("--mode", choices=["chat", "work", "codex"], default="chat")
    p_ask.add_argument("--prompt")
    p_ask.add_argument("--prompt-file")
    p_ask.add_argument("--title")
    p_ask.add_argument("--workdir", "-C")
    p_ask.add_argument("--project")
    p_ask.add_argument("--sandbox", choices=["read-only", "workspace-write", "danger-full-access"], default="read-only")
    p_ask.add_argument("--model", "-m")
    p_ask.add_argument("--effort")
    p_ask.add_argument("--image", "-i", action="append")
    p_ask.add_argument("--attachments", nargs="*")
    p_ask.add_argument("--backend", choices=["exec", "app-server"], default="exec")
    p_ask.add_argument("--thread-source")
    p_ask.add_argument("--screenshot", action="store_true")
    p_ask.add_argument("--open-desktop", action="store_true")
    p_ask.add_argument("--timeout", type=int, default=300)
    p_ask.add_argument("--idempotency-key")
    p_ask.add_argument("--allow-duplicate", action="store_true")

    # send (async wrapper)
    p_send = sub.add_parser("send", help="Send a task asynchronously and return task_id immediately")
    p_send.add_argument("--mode", choices=["chat", "work", "codex"], default="chat")
    p_send.add_argument("--prompt")
    p_send.add_argument("--prompt-file")
    p_send.add_argument("--title")
    p_send.add_argument("--workdir", "-C")
    p_send.add_argument("--project")
    p_send.add_argument("--sandbox", choices=["read-only", "workspace-write", "danger-full-access"], default="read-only")
    p_send.add_argument("--model", "-m")
    p_send.add_argument("--effort")
    p_send.add_argument("--image", "-i", action="append")
    p_send.add_argument("--attachments", nargs="*")
    p_send.add_argument("--backend", choices=["exec", "app-server"], default="exec")
    p_send.add_argument("--thread-source")
    p_send.add_argument("--screenshot", action="store_true")
    p_send.add_argument("--open-desktop", action="store_true")
    p_send.add_argument("--timeout", type=int, default=300)
    p_send.add_argument("--idempotency-key")
    p_send.add_argument("--allow-duplicate", action="store_true")

    # continue
    p_cont = sub.add_parser("continue", help="Continue an existing Chat or Codex session")
    p_cont.add_argument("ref", nargs="?", help="task_id, session_id, external_id, or unambiguous keyword")
    p_cont.add_argument("--last", action="store_true", help="Continue the most recent session")
    p_cont.add_argument("--mode", choices=["chat", "work", "codex"], help="Optional mode filter")
    p_cont.add_argument("--project", help="Optional project filter")
    p_cont.add_argument("--prompt")
    p_cont.add_argument("--prompt-file")
    p_cont.add_argument("--title")
    p_cont.add_argument("--workdir", "-C")
    p_cont.add_argument("--sandbox", choices=["read-only", "workspace-write", "danger-full-access"])
    p_cont.add_argument("--model", "-m")
    p_cont.add_argument("--effort")
    p_cont.add_argument("--image", "-i", action="append")
    p_cont.add_argument("--attachments", nargs="*")
    p_cont.add_argument("--backend", choices=["exec", "app-server"], default="exec")
    p_cont.add_argument("--async", dest="async_mode", action="store_true")
    p_cont.add_argument("--screenshot", action="store_true")
    p_cont.add_argument("--open-desktop", action="store_true")
    p_cont.add_argument("--timeout", type=int, default=300)
    p_cont.add_argument("--idempotency-key")
    p_cont.add_argument("--allow-duplicate", action="store_true")

    # list
    p_list = sub.add_parser("list", help="List managed GPT sessions or tasks")
    p_list.add_argument("--mode", choices=["chat", "work", "codex"])
    p_list.add_argument("--project")
    p_list.add_argument("--query", "-q")
    p_list.add_argument("--tasks", action="store_true", help="List individual tasks instead of sessions")
    p_list.add_argument("--status", choices=["queued", "running", "needs_auth", "completed", "failed", "cancelled"])
    p_list.add_argument("--limit", type=int, default=20)

    # open
    p_open = sub.add_parser("open", help="Open a managed session in ChatGPT Desktop or browser")
    p_open.add_argument("ref", nargs="?", help="task_id, session_id, external_id, or keyword")
    p_open.add_argument("--last", action="store_true")
    p_open.add_argument("--mode", choices=["chat", "work", "codex"])
    p_open.add_argument("--browser", action="store_true", help="Force opening Chat URL in default browser")
    p_open.add_argument("--screenshot-desktop", help="Optional path to capture ChatGPT Desktop window screenshot")

    # status
    p_status = sub.add_parser("status", help="Inspect status of a task or active tasks")
    p_status.add_argument("task_id", nargs="?")
    p_status.add_argument("--wait", action="store_true", help="Block until task reaches a terminal state")
    p_status.add_argument("--timeout", type=int, default=300)
    p_status.add_argument("--filter-status", choices=["queued", "running", "needs_auth", "completed", "failed", "cancelled"])
    p_status.add_argument("--limit", type=int, default=20)

    # result
    p_res = sub.add_parser("result", help="Fetch the final reply for a task")
    p_res.add_argument("task_id")
    p_res.add_argument("--wait", action="store_true")
    p_res.add_argument("--timeout", type=int, default=300)

    # review
    p_rev = sub.add_parser("review", help="Ask GPT to independently review Antigravity's analysis")
    p_rev.add_argument("--mode", choices=["chat", "work", "codex"], default="codex")
    p_rev.add_argument("--topic", required=True)
    p_rev.add_argument("--analysis")
    p_rev.add_argument("--analysis-file")
    p_rev.add_argument("--extra", default="")
    p_rev.add_argument("--workdir", "-C")
    p_rev.add_argument("--model", "-m")
    p_rev.add_argument("--effort")
    p_rev.add_argument("--async", dest="async_mode", action="store_true")
    p_rev.add_argument("--open-desktop", action="store_true")

    # queue (Codex native queue)
    p_q = sub.add_parser("queue", help="Queue a follow-up message on an existing Codex thread via `codex queue`")
    p_q.add_argument("ref", help="task_id, session_id, or thread_id")
    p_q.add_argument("--prompt", required=True)
    p_q.add_argument("--no-resume", action="store_true")

    # codex-read (App Server thread/read)
    p_cread = sub.add_parser("codex-read", help="Read a Codex thread's persisted turns via official app-server JSON-RPC")
    p_cread.add_argument("ref", help="task_id, session_id, or thread_id")

    # record-chat (for Antigravity built-in browser subagent interoperability)
    p_rec = sub.add_parser("record-chat", help="Record a Chat conversation created via Antigravity Browser Subagent")
    p_rec.add_argument("--conversation-id", required=True)
    p_rec.add_argument("--url", default="")
    p_rec.add_argument("--title", default="")
    p_rec.add_argument("--session-ref", default="")
    p_rec.add_argument("--reply")
    p_rec.add_argument("--reply-file")
    p_rec.add_argument("--screenshot-path", default="")

    # doctor
    p_doc = sub.add_parser("doctor", help="Run full health check on gpt-bridge")
    p_doc.add_argument("--probe-chat", action="store_true", help="Also launch/probe ChatGPT Web CDP login readiness")
    p_doc.add_argument("--codex-doctor", action="store_true", help="Also run `codex doctor --json`")

    # daemon
    p_d = sub.add_parser("daemon", help="Run local background queue daemon (and optionally keep Chrome CDP alive)")
    p_d.add_argument("--with-browser", action="store_true", help="Pre-launch and keep Chrome CDP browser alive")
    p_d.add_argument("--max-workers", type=int, default=4, help="Max concurrent async worker threads")

    # internal detached worker
    p_w = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_w.add_argument("--task-id", required=True)
    p_w.add_argument("--job-file", required=True)

    return p


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings()
    sm = SessionManager()

    try:
        cmd = args.command
        if cmd == "codex":
            return _handle_new_codex(args, sm, settings)
        if cmd == "chat":
            return _handle_new_chat(args, sm, settings, web_mode="chat")
        if cmd == "work":
            return _handle_new_chat(args, sm, settings, web_mode="work")
        if cmd == "ask":
            args.async_mode = False
            if args.mode == "codex":
                return _handle_new_codex(args, sm, settings)
            return _handle_new_chat(args, sm, settings, web_mode=args.mode)
        if cmd == "send":
            args.async_mode = True
            if args.mode == "codex":
                return _handle_new_codex(args, sm, settings)
            return _handle_new_chat(args, sm, settings, web_mode=args.mode)
        if cmd == "continue":
            return _handle_continue(args, sm, settings)
        if cmd == "list":
            return _handle_list(args, sm)
        if cmd == "open":
            return _handle_open(args, sm)
        if cmd == "status":
            return _handle_status(args, sm)
        if cmd == "result":
            return _handle_result(args, sm)
        if cmd == "review":
            analysis = (
                Path(args.analysis_file).read_text(encoding="utf-8")
                if args.analysis_file
                else (args.analysis or "")
            )
            if not analysis.strip():
                raise ValueError("Provide --analysis or --analysis-file for review.")
            args.prompt = build_review_prompt(args.topic, analysis, args.extra)
            args.prompt_file = None
            args.title = f"Review: {args.topic}"[:80]
            args.sandbox = "read-only"
            args.image = []
            args.attachments = []
            args.backend = "exec"
            args.thread_source = None
            args.screenshot = False
            args.timeout = 300
            args.project = args.workdir
            args.idempotency_key = None
            args.allow_duplicate = False
            return _handle_new_codex(args, sm, settings) if args.mode == "codex" else _handle_new_chat(args, sm, settings, web_mode=args.mode)
        if cmd == "queue":
            try:
                sess = sm.resolve_session(args.ref, mode="codex")
                tid = sess["external_id"]
                wd = sess.get("project") or os.getcwd()
            except KeyError:
                tid = args.ref
                wd = os.getcwd()
            res = queue_codex_message(tid, args.prompt, workdir=wd, resume=(not args.no_resume))
            _emit(res, args.json)
            return 0 if res.get("queued") else 1
        if cmd == "codex-read":
            try:
                sess = sm.resolve_session(args.ref, mode="codex")
                tid = sess["external_id"]
                wd = sess.get("project") or os.getcwd()
            except KeyError:
                tid = args.ref
                wd = os.getcwd()
            with CodexAppServerClient(workdir=wd) as client:
                data = client.thread_read(tid, include_turns=True)
            _emit(data, args.json)
            return 0
        if cmd == "record-chat":
            return _handle_record_chat(args, sm, settings)
        if cmd == "doctor":
            rep = run_doctor(probe_chat=args.probe_chat, include_codex_doctor=args.codex_doctor)
            _emit(rep, args.json, format_doctor_text)
            return 0 if rep["healthy"] else 1
        if cmd == "daemon":
            return _handle_daemon(args, sm, settings)
        if cmd == "_worker":
            return _handle_worker(args, sm, settings)
        raise ValueError(f"Unknown command: {cmd}")
    except Exception as exc:
        err = redact_secrets(str(exc))
        if getattr(args, "json", False):
            print(json.dumps({"error": err}, ensure_ascii=False))
        else:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
