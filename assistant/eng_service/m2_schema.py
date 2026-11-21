"""Additive M2 schema for the engineering service.

Nothing here rewrites M1 tables. New columns are added only when absent, new tables use
IF NOT EXISTS, and review_state is guarded by a trigger so only the four defined values can be
stored even though SQLite cannot add a CHECK constraint to an existing column.
"""
from __future__ import annotations

import sqlite3

REVIEW_STATES = ("none", "pending", "approved", "rejected")

TASK_COLUMNS = [
    ("review_state", "TEXT NOT NULL DEFAULT 'none'"),
    ("reviewed_by", "TEXT"),
    ("reviewed_at", "TEXT"),
    ("execution_id", "INTEGER REFERENCES executions(id)"),
]

NEW_TABLES = {
    "schema_meta": """CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    "executions": """CREATE TABLE IF NOT EXISTS executions (
        id INTEGER PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        job_id TEXT NOT NULL UNIQUE,
        workspace_key TEXT NOT NULL,
        repo_key TEXT NOT NULL,
        base_branch TEXT NOT NULL,
        base_commit TEXT,
        role TEXT NOT NULL,
        state TEXT NOT NULL,
        exit_code INTEGER,
        error TEXT,
        stdout_offset INTEGER NOT NULL DEFAULT 0,
        stderr_offset INTEGER NOT NULL DEFAULT 0,
        diff_digest TEXT,
        cancel_requested_at TEXT,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        updated_at TEXT NOT NULL
    )""",
    "engineering_artifacts": """CREATE TABLE IF NOT EXISTS engineering_artifacts (
        id INTEGER PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
        execution_id INTEGER REFERENCES executions(id) ON DELETE SET NULL,
        kind TEXT NOT NULL,
        name TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        bytes INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        meta TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        UNIQUE (execution_id, kind)
    )""",
}

NEW_INDEXES = {
    "executions_session_state": "CREATE INDEX IF NOT EXISTS executions_session_state ON executions(session_id, state)",
    "executions_task": "CREATE INDEX IF NOT EXISTS executions_task ON executions(task_id)",
    "executions_state": "CREATE INDEX IF NOT EXISTS executions_state ON executions(state)",
    "artifacts_session_task": "CREATE INDEX IF NOT EXISTS artifacts_session_task"
                               " ON engineering_artifacts(session_id, task_id)",
}

REVIEW_TRIGGER = """CREATE TRIGGER IF NOT EXISTS tasks_review_state_guard
BEFORE UPDATE OF review_state ON tasks
WHEN NEW.review_state NOT IN ('none','pending','approved','rejected')
BEGIN
    SELECT RAISE(ABORT, 'invalid review_state');
END"""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _objects(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','index','trigger')")}


def pending_changes(conn: sqlite3.Connection) -> list[str]:
    if not _columns(conn, "tasks"):
        return ["tasks table missing (M1 schema not initialised)"]
    have_cols = _columns(conn, "tasks")
    have = _objects(conn)
    out = [f"tasks.{name}" for name, _ in TASK_COLUMNS if name not in have_cols]
    out += [f"table {name}" for name in NEW_TABLES if name not in have]
    out += [f"index {name}" for name in NEW_INDEXES if name not in have]
    if "tasks_review_state_guard" not in have:
        out.append("trigger tasks_review_state_guard")
    if "schema_meta" in have:
        row = conn.execute("SELECT value FROM schema_meta WHERE key='m2_applied'").fetchone()
        if row is None or row[0] != "1":
            out.append("schema_meta.m2_applied")
    return out


def ensure_m2_schema(conn: sqlite3.Connection) -> None:
    """Apply every missing piece. Safe to call on every startup.

    The caller owns the transaction if it wants one; this function never commits.
    """
    if not _columns(conn, "tasks"):
        raise RuntimeError("tasks table missing (M1 schema not initialised)")
    for ddl in NEW_TABLES.values():
        conn.execute(ddl)
    have_cols = _columns(conn, "tasks")
    for name, ddl in TASK_COLUMNS:
        if name not in have_cols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}")
    for ddl in NEW_INDEXES.values():
        conn.execute(ddl)
    conn.execute(REVIEW_TRIGGER)
    conn.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('m2_applied', '1')")
