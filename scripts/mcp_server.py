"""Zero-dependency local stdio MCP Server for gpt-bridge (JSON-RPC 2.0 over newline-delimited stdio)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_BRIDGE_PY = _SCRIPT_DIR / "bridge.py"

SERVER_INFO = {"name": "gpt-bridge", "version": "1.0.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "gpt_chat",
        "description": "Create a new ChatGPT cloud conversation (synced to Desktop/Web/Mobile) and send a prompt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Original prompt text to send"},
                "title": {"type": "string", "description": "Optional session title"},
                "async_mode": {"type": "boolean", "description": "If true, dispatch asynchronously and return task_id immediately"},
                "open_desktop": {"type": "boolean", "description": "Open conversation in ChatGPT Desktop after completion"},
                "attachments": {"type": "array", "items": {"type": "string"}, "description": "Optional local file paths to attach"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "gpt_work",
        "description": "Create a new ChatGPT Work mode cloud conversation (synced to Desktop/Web/Mobile) and send a prompt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Original prompt text to send in Work mode"},
                "title": {"type": "string", "description": "Optional session title"},
                "async_mode": {"type": "boolean", "description": "If true, dispatch asynchronously and return task_id immediately"},
                "open_desktop": {"type": "boolean", "description": "Open conversation in ChatGPT Desktop after completion"},
                "attachments": {"type": "array", "items": {"type": "string"}, "description": "Optional local file paths to attach"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "gpt_codex",
        "description": "Create a new persistent Codex local session (read-only by default) and run a task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Task prompt for Codex"},
                "workdir": {"type": "string", "description": "Project working directory"},
                "sandbox": {"type": "string", "enum": ["read-only", "workspace-write"], "default": "read-only"},
                "model": {"type": "string", "description": "Optional model override"},
                "effort": {"type": "string", "description": "Optional reasoning effort override"},
                "title": {"type": "string"},
                "async_mode": {"type": "boolean"},
                "open_desktop": {"type": "boolean"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "gpt_continue",
        "description": "Continue an existing Chat or Codex session by task_id, session_id, external_id, keyword, or last=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "task_id, session_id, external_id, or unambiguous title keyword"},
                "last": {"type": "boolean", "description": "Continue most recent session"},
                "mode": {"type": "string", "enum": ["chat", "work", "codex"]},
                "prompt": {"type": "string", "description": "Follow-up message"},
                "async_mode": {"type": "boolean"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "gpt_list",
        "description": "List managed GPT Bridge sessions or tasks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["chat", "work", "codex"]},
                "query": {"type": "string"},
                "tasks": {"type": "boolean"},
                "limit": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "gpt_status",
        "description": "Check status of a specific task or active background tasks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "wait": {"type": "boolean"},
            },
        },
    },
    {
        "name": "gpt_result",
        "description": "Fetch the final reply and metadata for a task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "wait": {"type": "boolean"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "gpt_open",
        "description": "Open a managed Codex or Chat session in ChatGPT Desktop.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "last": {"type": "boolean"},
                "mode": {"type": "string", "enum": ["chat", "work", "codex"]},
            },
        },
    },
    {
        "name": "gpt_doctor",
        "description": "Run diagnostics on gpt-bridge, Codex CLI, ChatGPT Desktop, Chrome CDP, and SQLite session store.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "probe_chat": {"type": "boolean"},
            },
        },
    },
]


def _run_bridge_cli(cli_args: list[str], stdin_text: str | None = None) -> tuple[int, str]:
    cmd = [sys.executable, str(_BRIDGE_PY), "--json", *cli_args]
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    res = subprocess.run(
        cmd,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=330,
    )
    output = res.stdout.strip() or res.stderr.strip() or json.dumps({"exit_code": res.returncode})
    return res.returncode, output


def _dispatch_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    cli: list[str] = []
    stdin_text: str | None = None

    if name in ("gpt_chat", "gpt_work"):
        cli.append("work" if name == "gpt_work" else "chat")
        stdin_text = str(args["prompt"])
        if args.get("title"):
            cli.extend(["--title", str(args["title"])])
        if args.get("async_mode"):
            cli.append("--async")
        if args.get("open_desktop"):
            cli.append("--open-desktop")
        if args.get("attachments"):
            cli.append("--attachments")
            cli.extend(str(a) for a in args["attachments"])
    elif name == "gpt_codex":
        cli.append("codex")
        stdin_text = str(args["prompt"])
        if args.get("workdir"):
            cli.extend(["--workdir", str(args["workdir"])])
        if args.get("sandbox"):
            cli.extend(["--sandbox", str(args["sandbox"])])
        if args.get("model"):
            cli.extend(["--model", str(args["model"])])
        if args.get("effort"):
            cli.extend(["--effort", str(args["effort"])])
        if args.get("title"):
            cli.extend(["--title", str(args["title"])])
        if args.get("async_mode"):
            cli.append("--async")
        if args.get("open_desktop"):
            cli.append("--open-desktop")
    elif name == "gpt_continue":
        cli.append("continue")
        if args.get("ref"):
            cli.append(str(args["ref"]))
        if args.get("last"):
            cli.append("--last")
        if args.get("mode"):
            cli.extend(["--mode", str(args["mode"])])
        if args.get("async_mode"):
            cli.append("--async")
        stdin_text = str(args["prompt"])
    elif name == "gpt_list":
        cli.append("list")
        if args.get("mode"):
            cli.extend(["--mode", str(args["mode"])])
        if args.get("query"):
            cli.extend(["--query", str(args["query"])])
        if args.get("tasks"):
            cli.append("--tasks")
        if args.get("limit"):
            cli.extend(["--limit", str(int(args["limit"]))])
    elif name == "gpt_status":
        cli.append("status")
        if args.get("task_id"):
            cli.append(str(args["task_id"]))
        if args.get("wait"):
            cli.append("--wait")
    elif name == "gpt_result":
        cli.extend(["result", str(args["task_id"])])
        if args.get("wait"):
            cli.append("--wait")
    elif name == "gpt_open":
        cli.append("open")
        if args.get("ref"):
            cli.append(str(args["ref"]))
        if args.get("last"):
            cli.append("--last")
        if args.get("mode"):
            cli.extend(["--mode", str(args["mode"])])
    elif name == "gpt_doctor":
        cli.append("doctor")
        if args.get("probe_chat"):
            cli.append("--probe-chat")
    else:
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}

    code, out = _run_bridge_cli(cli, stdin_text=stdin_text)
    return {
        "content": [{"type": "text", "text": out}],
        "isError": code not in (0, 3),
    }


def _send_response(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        # Notifications have no id and require no response
        if req_id is None:
            continue

        try:
            if method == "initialize":
                result = {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                tool_name = str(params.get("name", ""))
                tool_args = params.get("arguments") or {}
                result = _dispatch_tool(tool_name, tool_args)
            else:
                _send_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                )
                continue

            _send_response({"jsonrpc": "2.0", "id": req_id, "result": result})
        except Exception as exc:
            _send_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(exc)},
                }
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
