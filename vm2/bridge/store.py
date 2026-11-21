"""M2 storage for the DSH bridge: additive schema on the legacy `tasks` table, the shared two-slot queue,
compare-and-set state transitions, job events and workspace records.

Every write that depends on current state runs inside BEGIN IMMEDIATE, so the legacy worker thread and the
engineering scheduler can never both promote jobs past the slot limit.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Iterable

MAX_SLOTS = 2
ACTIVE = ("starting", "running")
TASK_COLUMNS = [  # (name, DDL) added to the legacy tasks table
    ("kind", "TEXT NOT NULL DEFAULT 'legacy'"),
    ("unit_name", "TEXT"),
    ("stdout_path", "TEXT"),
    ("stderr_path", "TEXT"),
    ("meta_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("workspace_key", "TEXT"),
    ("cancel_requested_at", "REAL"),
]
WORKSPACE_FIELDS = ("job_id", "repo_key", "repo_url", "base_branch", "base_commit_requested",
                    "base_commit_resolved", "branch", "path", "state", "error", "patch_path",
                    "untracked_path", "manifest_path", "snapshot_at")
NEW_TABLES = {
    "workspaces": """CREATE TABLE IF NOT EXISTS workspaces (
        workspace_key TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, repo_key TEXT NOT NULL,
        repo_url TEXT NOT NULL, base_branch TEXT NOT NULL, base_commit_requested TEXT,
        base_commit_resolved TEXT NOT NULL, branch TEXT NOT NULL, path TEXT NOT NULL, state TEXT NOT NULL,
        error TEXT, patch_path TEXT, untracked_path TEXT, manifest_path TEXT, snapshot_at REAL,
        created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    "job_events": """CREATE TABLE IF NOT EXISTS job_events (
        job_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE, seq INTEGER NOT NULL,
        type TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL,
        PRIMARY KEY (job_id, seq))""",
    "schema_meta": "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)",
}
NEW_INDEXES = {
    "jobs_status_created": "CREATE INDEX IF NOT EXISTS jobs_status_created ON tasks(status, created_at)",
    "jobs_kind_status": "CREATE INDEX IF NOT EXISTS jobs_kind_status ON tasks(kind, status)",
}


def connect(db_path) -> sqlite3.Connection:
    """Autocommit connection (explicit BEGIN IMMEDIATE for multi-statement writes)."""
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class _Tx:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")


def tx(conn: sqlite3.Connection) -> _Tx:
    return _Tx(conn)


# ---------- schema ----------
def pending_changes(conn: sqlite3.Connection) -> list[str]:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if not cols:
        return ["tasks table missing (legacy schema not initialised)"]
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
    out = [f"tasks.{name}" for name, _ in TASK_COLUMNS if name not in cols]
    out += [f"table {t}" for t in NEW_TABLES if t not in have]
    out += [f"index {i}" for i in NEW_INDEXES if i not in have]
    if "schema_meta" not in have or conn.execute(
            "SELECT 1 FROM schema_meta WHERE key='m2_applied' AND value='1'").fetchone() is None:
        out.append("schema_meta.m2_applied")
    return out


def init_schema(conn: sqlite3.Connection) -> list[str]:
    """Apply the M2 additions that are missing; returns what was applied ([] when already current)."""
    todo = pending_changes(conn)
    if not todo:
        return []
    if todo == ["tasks table missing (legacy schema not initialised)"]:
        raise RuntimeError("legacy tasks table missing; run the bridge's legacy init first")
    with tx(conn) as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
        for name, ddl in TASK_COLUMNS:
            if name not in cols:
                c.execute(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}")
        for ddl in NEW_TABLES.values():
            c.execute(ddl)
        for ddl in NEW_INDEXES.values():
            c.execute(ddl)
        c.execute("INSERT INTO schema_meta (key, value) VALUES ('m2_applied','1') "
                  "ON CONFLICT(key) DO UPDATE SET value='1'")
    return todo


# ---------- jobs ----------
def get_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tasks WHERE task_id=?", (job_id,)).fetchone()


def by_idem(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tasks WHERE idempotency_key=?", (key,)).fetchone()


def create_job(conn: sqlite3.Connection, row: dict) -> None:
    cols = ", ".join(row)
    conn.execute(f"INSERT INTO tasks ({cols}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def active_count(conn: sqlite3.Connection) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM tasks WHERE status IN {ACTIVE}").fetchone()[0]


def active_by_kind(conn: sqlite3.Connection) -> dict:
    return dict(conn.execute(f"SELECT kind, COUNT(*) FROM tasks WHERE status IN {ACTIVE} GROUP BY kind").fetchall())


def queued_by_kind(conn: sqlite3.Connection) -> dict:
    return dict(conn.execute("SELECT kind, COUNT(*) FROM tasks WHERE status='queued' GROUP BY kind").fetchall())


def next_queued(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tasks WHERE status='queued' ORDER BY created_at, task_id LIMIT 1").fetchone()


def queue_position(conn: sqlite3.Connection, job_id: str) -> int | None:
    row = get_job(conn, job_id)
    if row is None or row["status"] != "queued":
        return None
    return conn.execute("SELECT COUNT(*) FROM tasks WHERE status='queued' AND "
                        "(created_at < ? OR (created_at = ? AND task_id <= ?))",
                        (row["created_at"], row["created_at"], job_id)).fetchone()[0]


def claim_slot(conn: sqlite3.Connection, job_id: str, limit: int = MAX_SLOTS) -> bool:
    """The single slot authority. Atomically: the job must be the globally oldest queued job and fewer than
    `limit` jobs may be starting/running; then it moves to `starting`. Returns False otherwise."""
    with tx(conn) as c:
        oldest = c.execute("SELECT task_id FROM tasks WHERE status='queued' "
                           "ORDER BY created_at, task_id LIMIT 1").fetchone()
        if oldest is None or oldest[0] != job_id:
            return False
        if c.execute(f"SELECT COUNT(*) FROM tasks WHERE status IN {ACTIVE}").fetchone()[0] >= limit:
            return False
        c.execute("UPDATE tasks SET status='starting', started_at=? WHERE task_id=? AND status='queued'",
                  (time.time(), job_id))
        return True


def transition(conn: sqlite3.Connection, job_id: str, from_: str | Iterable[str], to: str, **fields) -> bool:
    """Compare-and-set: only moves the job if its current status is one of `from_`."""
    froms = (from_,) if isinstance(from_, str) else tuple(from_)
    sets = ", ".join(["status=?"] + [f"{k}=?" for k in fields])
    marks = ", ".join("?" * len(froms))
    with tx(conn) as c:
        cur = c.execute(f"UPDATE tasks SET {sets} WHERE task_id=? AND status IN ({marks})",
                        (to, *fields.values(), job_id, *froms))
        return cur.rowcount == 1


def update_fields(conn: sqlite3.Connection, job_id: str, **fields) -> None:
    if fields:
        conn.execute(f"UPDATE tasks SET {', '.join(f'{k}=?' for k in fields)} WHERE task_id=?",
                     (*fields.values(), job_id))


def add_event(conn: sqlite3.Connection, job_id: str, type_: str, payload: dict | None = None) -> int:
    with tx(conn) as c:
        seq = c.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM job_events WHERE job_id=?", (job_id,)).fetchone()[0]
        c.execute("INSERT INTO job_events (job_id, seq, type, payload, created_at) VALUES (?,?,?,?,?)",
                  (job_id, seq, type_, json.dumps(payload or {}), time.time()))
        return seq


def events(conn: sqlite3.Connection, job_id: str, after: int = 0) -> list[dict]:
    return [{"seq": r["seq"], "type": r["type"], "payload": json.loads(r["payload"]), "at": r["created_at"]}
            for r in conn.execute("SELECT * FROM job_events WHERE job_id=? AND seq>? ORDER BY seq", (job_id, after))]


# ---------- workspaces ----------
def get_workspace(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM workspaces WHERE workspace_key=?", (key,)).fetchone()


def workspace_set(conn: sqlite3.Connection, key: str, **fields) -> None:
    bad = set(fields) - set(WORKSPACE_FIELDS)
    if bad:
        raise ValueError(f"unknown workspace fields: {sorted(bad)}")
    now = time.time()
    with tx(conn) as c:
        if c.execute("SELECT 1 FROM workspaces WHERE workspace_key=?", (key,)).fetchone():
            if fields:
                c.execute(f"UPDATE workspaces SET {', '.join(f'{k}=?' for k in fields)}, updated_at=? "
                          "WHERE workspace_key=?", (*fields.values(), now, key))
        else:
            row = {"workspace_key": key, **fields, "created_at": now, "updated_at": now}
            c.execute(f"INSERT INTO workspaces ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                      tuple(row.values()))
