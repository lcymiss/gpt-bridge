"""SQLite-backed session and task index manager with WAL concurrency & recovery."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from common import (
    is_pid_alive,
    load_settings,
    local_date_tag,
    resolve_skill_path,
    utc_now_iso,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK(mode IN ('chat', 'work', 'codex')),
    external_id TEXT,
    title TEXT NOT NULL,
    project TEXT DEFAULT '',
    model TEXT DEFAULT '',
    effort TEXT DEFAULT '',
    sandbox TEXT DEFAULT '',
    conversation_url TEXT DEFAULT '',
    desktop_deep_link TEXT DEFAULT '',
    turn_count INTEGER DEFAULT 0,
    last_task_id TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sessions_mode_updated
    ON sessions(mode, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_external
    ON sessions(external_id);
CREATE INDEX IF NOT EXISTS idx_sessions_project
    ON sessions(project);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    parent_task_id TEXT DEFAULT '',
    mode TEXT NOT NULL CHECK(mode IN ('chat', 'work', 'codex')),
    status TEXT NOT NULL CHECK(status IN ('queued', 'running', 'needs_auth', 'completed', 'failed', 'cancelled')),
    idempotency_key TEXT DEFAULT '',
    title TEXT NOT NULL,
    model TEXT DEFAULT '',
    effort TEXT DEFAULT '',
    sandbox TEXT DEFAULT '',
    project TEXT DEFAULT '',
    result_path TEXT DEFAULT '',
    screenshot_path TEXT DEFAULT '',
    error_message TEXT DEFAULT '',
    worker_pid INTEGER DEFAULT 0,
    meta_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT DEFAULT '',
    FOREIGN KEY (session_id) REFERENCES sessions(session_id)
);

CREATE INDEX IF NOT EXISTS idx_tasks_session
    ON tasks(session_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_status
    ON tasks(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_idem
    ON tasks(idempotency_key);
"""


class AmbiguousSessionError(ValueError):
    """Raised when a fuzzy query matches multiple sessions."""

    def __init__(self, query: str, matches: list[dict[str, Any]]) -> None:
        self.query = query
        self.matches = matches
        summary = "; ".join(
            f"{m.get('last_task_id') or m['session_id'][:8]} [{m['mode']}] {m['title']}"
            for m in matches[:5]
        )
        super().__init__(
            f"Multiple sessions matched '{query}'. Specify exact task_id, session_id, or external_id. "
            f"Candidates: {summary}"
        )


class DuplicateTaskError(RuntimeError):
    """Raised when an identical idempotency_key already exists in active or completed state."""

    def __init__(self, existing_task: dict[str, Any]) -> None:
        self.existing_task = existing_task
        super().__init__(
            f"Duplicate submission prevented: task {existing_task['task_id']} "
            f"(status={existing_task['status']}) already exists for this idempotency_key."
        )


class SessionManager:
    """Thread- and multi-process-safe SQLite store for GPT Bridge sessions and tasks."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            settings = load_settings()
            self.db_path = resolve_skill_path(settings["storage"]["db_path"])
        else:
            self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level="IMMEDIATE" if immediate else None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            if immediate:
                conn.commit()
        except Exception:
            if immediate:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect(immediate=False) as conn:
            conn.executescript(SCHEMA_SQL)
            self._migrate_work_mode_if_needed(conn)

    def _migrate_work_mode_if_needed(self, conn: sqlite3.Connection) -> None:
        """Losslessly upgrade legacy ('chat', 'codex') CHECK constraints to ('chat', 'work', 'codex')."""
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name IN ('sessions', 'tasks')"
        ).fetchall()
        needs_migration = any(
            r["sql"] and "'work'" not in r["sql"] for r in rows
        )
        if not needs_migration:
            return
        conn.execute("PRAGMA foreign_keys=OFF;")
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("ALTER TABLE tasks RENAME TO tasks_old;")
            conn.execute("ALTER TABLE sessions RENAME TO sessions_old;")
            conn.executescript(SCHEMA_SQL)
            conn.execute("INSERT INTO sessions SELECT * FROM sessions_old;")
            conn.execute("INSERT INTO tasks SELECT * FROM tasks_old;")
            conn.execute("DROP TABLE tasks_old;")
            conn.execute("DROP TABLE sessions_old;")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys=ON;")

    def _next_task_id(self, conn: sqlite3.Connection) -> str:
        prefix = f"GPT-{local_date_tag()}-"
        row = conn.execute(
            "SELECT task_id FROM tasks WHERE task_id LIKE ? ORDER BY task_id DESC LIMIT 1",
            (f"{prefix}%",),
        ).fetchone()
        if not row:
            seq = 1
        else:
            try:
                seq = int(row["task_id"].rsplit("-", 1)[1]) + 1
            except (ValueError, IndexError):
                seq = 1
        return f"{prefix}{seq:03d}"

    def create_session(
        self,
        *,
        mode: str,
        title: str,
        project: str = "",
        model: str = "",
        effort: str = "",
        sandbox: str = "",
        external_id: str = "",
        conversation_url: str = "",
        desktop_deep_link: str = "",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        session_id = str(uuid.uuid4())
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, mode, external_id, title, project, model, effort, sandbox,
                    conversation_url, desktop_deep_link, turn_count, last_task_id,
                    created_at, updated_at, archived
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?, 0)
                """,
                (
                    session_id,
                    mode,
                    external_id or "",
                    title,
                    project or "",
                    model or "",
                    effort or "",
                    sandbox or "",
                    conversation_url or "",
                    desktop_deep_link or "",
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            return dict(row)

    def update_session(self, session_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "external_id",
            "title",
            "project",
            "model",
            "effort",
            "sandbox",
            "conversation_url",
            "desktop_deep_link",
            "turn_count",
            "last_task_id",
            "archived",
        }
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if not updates:
            return self.get_session(session_id)
        updates["updated_at"] = utc_now_iso()
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [session_id]
        with self._connect(immediate=True) as conn:
            conn.execute(f"UPDATE sessions SET {set_clause} WHERE session_id = ?", values)
            row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            return dict(row) if row else None

    def increment_turn_count(self, session_id: str, last_task_id: str) -> None:
        now = utc_now_iso()
        with self._connect(immediate=True) as conn:
            conn.execute(
                """
                UPDATE sessions
                SET turn_count = turn_count + 1, last_task_id = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (last_task_id, now, session_id),
            )

    def create_task(
        self,
        *,
        session_id: str,
        mode: str,
        title: str,
        parent_task_id: str = "",
        status: str = "queued",
        idempotency_key: str = "",
        allow_duplicate: bool = False,
        model: str = "",
        effort: str = "",
        sandbox: str = "",
        project: str = "",
        worker_pid: int = 0,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        with self._connect(immediate=True) as conn:
            if idempotency_key and not allow_duplicate:
                existing = conn.execute(
                    """
                    SELECT * FROM tasks
                    WHERE idempotency_key = ? AND status IN ('queued', 'running', 'needs_auth', 'completed')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (idempotency_key,),
                ).fetchone()
                if existing:
                    raise DuplicateTaskError(dict(existing))

            task_id = self._next_task_id(conn)
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, session_id, parent_task_id, mode, status, idempotency_key,
                    title, model, effort, sandbox, project, result_path, screenshot_path,
                    error_message, worker_pid, meta_json, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', '', ?, ?, ?, ?, '')
                """,
                (
                    task_id,
                    session_id,
                    parent_task_id or "",
                    mode,
                    status,
                    idempotency_key or "",
                    title,
                    model or "",
                    effort or "",
                    sandbox or "",
                    project or "",
                    int(worker_pid or 0),
                    meta_json,
                    now,
                    now,
                ),
            )
            conn.execute(
                "UPDATE sessions SET last_task_id = ?, updated_at = ? WHERE session_id = ?",
                (task_id, now, session_id),
            )
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return self._enrich_task(conn, dict(row))

    def update_task(self, task_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "status",
            "title",
            "model",
            "effort",
            "sandbox",
            "result_path",
            "screenshot_path",
            "error_message",
            "worker_pid",
            "completed_at",
        }
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if "meta" in fields and fields["meta"] is not None:
            updates["meta_json"] = json.dumps(fields["meta"], ensure_ascii=False)
        if not updates:
            return self.get_task(task_id)
        now = utc_now_iso()
        updates["updated_at"] = now
        if updates.get("status") in ("completed", "failed", "cancelled") and "completed_at" not in updates:
            updates["completed_at"] = now
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [task_id]
        with self._connect(immediate=True) as conn:
            conn.execute(f"UPDATE tasks SET {set_clause} WHERE task_id = ?", values)
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return self._enrich_task(conn, dict(row)) if row else None

    def _enrich_task(self, conn: sqlite3.Connection, task: dict[str, Any]) -> dict[str, Any]:
        sess = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (task["session_id"],)
        ).fetchone()
        if sess:
            s = dict(sess)
            task["conversation_id"] = s.get("external_id", "")
            task["external_id"] = s.get("external_id", "")
            task["conversation_url"] = s.get("conversation_url", "")
            task["desktop_deep_link"] = s.get("desktop_deep_link", "")
            task["turn_count"] = s.get("turn_count", 0)
        try:
            task["meta"] = json.loads(task.get("meta_json") or "{}")
        except json.JSONDecodeError:
            task["meta"] = {}
        return task

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_task(self, task_id: str, reconcile: bool = True) -> dict[str, Any] | None:
        if reconcile:
            self.reconcile_stale_tasks()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return self._enrich_task(conn, dict(row)) if row else None

    def reconcile_stale_tasks(self) -> list[str]:
        """Detect running tasks whose worker process died unexpectedly and mark them failed."""
        reconciled: list[str] = []
        with self._connect(immediate=True) as conn:
            rows = conn.execute(
                "SELECT task_id, worker_pid FROM tasks WHERE status IN ('queued', 'running') AND worker_pid > 0"
            ).fetchall()
            now = utc_now_iso()
            for r in rows:
                pid = int(r["worker_pid"])
                if not is_pid_alive(pid):
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'failed',
                            error_message = CASE
                                WHEN error_message = '' THEN 'Worker process exited unexpectedly before reporting completion (PID ' || ? || '). Check session state before retrying to avoid duplicate sends.'
                                ELSE error_message
                            END,
                            updated_at = ?,
                            completed_at = ?
                        WHERE task_id = ? AND status IN ('queued', 'running')
                        """,
                        (str(pid), now, now, r["task_id"]),
                    )
                    reconciled.append(r["task_id"])
        return reconciled

    def list_sessions(
        self,
        *,
        mode: str | None = None,
        project: str | None = None,
        query: str | None = None,
        limit: int = 20,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_archived:
            clauses.append("archived = 0")
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        if project:
            clauses.append("LOWER(project) LIKE ?")
            params.append(f"%{project.lower()}%")
        if query:
            q = f"%{query.lower()}%"
            clauses.append(
                "(LOWER(title) LIKE ? OR LOWER(external_id) LIKE ? OR LOWER(session_id) LIKE ? OR LOWER(last_task_id) LIKE ? OR LOWER(project) LIKE ?)"
            )
            params.extend([q, q, q, q, q])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM sessions {where} ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def list_tasks(
        self,
        *,
        mode: str | None = None,
        status: str | None = None,
        session_id: str | None = None,
        limit: int = 20,
        reconcile: bool = True,
    ) -> list[dict[str, Any]]:
        if reconcile:
            self.reconcile_stale_tasks()
        clauses: list[str] = []
        params: list[Any] = []
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tasks {where} ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._enrich_task(conn, dict(r)) for r in rows]

    def resolve_session(
        self,
        ref: str | None = None,
        *,
        mode: str | None = None,
        project: str | None = None,
        use_last: bool = False,
    ) -> dict[str, Any]:
        """Resolve a session by task_id, session_id, external_id, or unambiguous keyword."""
        with self._connect() as conn:
            if ref:
                r = ref.strip()
                # 1. Exact task_id match
                t = conn.execute("SELECT session_id FROM tasks WHERE task_id = ?", (r,)).fetchone()
                if t:
                    s = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (t["session_id"],)).fetchone()
                    if s:
                        return dict(s)

                # 2. Exact session_id or external_id match
                s = conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ? OR external_id = ?",
                    (r, r),
                ).fetchone()
                if s:
                    return dict(s)

                # 3. Prefix match on session_id / external_id
                if len(r) >= 6:
                    rows = conn.execute(
                        "SELECT * FROM sessions WHERE session_id LIKE ? OR external_id LIKE ? ORDER BY updated_at DESC",
                        (f"{r}%", f"{r}%"),
                    ).fetchall()
                    if len(rows) == 1:
                        return dict(rows[0])
                    if len(rows) > 1:
                        raise AmbiguousSessionError(r, [dict(x) for x in rows])

                # 4. Keyword match on title/project (strict disambiguation!)
                clauses = ["archived = 0", "(LOWER(title) LIKE ? OR LOWER(project) LIKE ?)"]
                params: list[Any] = [f"%{r.lower()}%", f"%{r.lower()}%"]
                if mode:
                    clauses.append("mode = ?")
                    params.append(mode)
                rows = conn.execute(
                    f"SELECT * FROM sessions WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT 10",
                    params,
                ).fetchall()
                if len(rows) == 1:
                    return dict(rows[0])
                if len(rows) > 1:
                    raise AmbiguousSessionError(r, [dict(x) for x in rows])
                raise KeyError(f"No session found matching '{r}'.")

            if use_last:
                clauses = ["archived = 0"]
                params = []
                if mode:
                    clauses.append("mode = ?")
                    params.append(mode)
                if project:
                    clauses.append("LOWER(project) = ?")
                    params.append(project.lower())
                row = conn.execute(
                    f"SELECT * FROM sessions WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT 1",
                    params,
                ).fetchone()
                if row:
                    return dict(row)
                raise KeyError("No recent session found matching the criteria.")

            raise ValueError("Provide a session reference (task_id/session_id/external_id/keyword) or --last.")

    def check_integrity(self) -> dict[str, Any]:
        with self._connect() as conn:
            res = conn.execute("PRAGMA integrity_check;").fetchone()[0]
            sess_count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            task_count = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            active_count = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status IN ('queued', 'running', 'needs_auth')"
            ).fetchone()[0]
        return {
            "db_path": str(self.db_path),
            "integrity": res,
            "sessions_count": sess_count,
            "tasks_count": task_count,
            "active_tasks_count": active_count,
        }
