"""Mission tables (M3). Additive only: M1/M2 tables are never altered, so older code runs on a migrated DB."""
from __future__ import annotations

import sqlite3

TABLES = {
    # one row per goal; session_id is the M1 session holding its tasks, approvals and events
    "mc_goals": """CREATE TABLE IF NOT EXISTS mc_goals (
        session_id INTEGER PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
        kind TEXT NOT NULL, goal TEXT NOT NULL, title TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'dashboard', source_ref TEXT NOT NULL DEFAULT '',
        idem_key TEXT NOT NULL, priority TEXT NOT NULL DEFAULT 'medium', project TEXT NOT NULL DEFAULT '',
        depth TEXT NOT NULL DEFAULT 'standard',
        state TEXT NOT NULL DEFAULT 'queued'
          CHECK (state IN ('queued','running','awaiting_approval','done','failed','cancelled')),
        paused INTEGER NOT NULL DEFAULT 0, token_budget INTEGER NOT NULL DEFAULT 0,
        result_artifact INTEGER, summary TEXT NOT NULL DEFAULT '', error TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT)""",
    "mc_tasks": """CREATE TABLE IF NOT EXISTS mc_tasks (
        task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
        session_id INTEGER NOT NULL, kind TEXT NOT NULL, agent TEXT NOT NULL, title TEXT NOT NULL,
        priority INTEGER NOT NULL DEFAULT 1, brief TEXT NOT NULL DEFAULT '{}',
        soft_fail INTEGER NOT NULL DEFAULT 0, not_before REAL NOT NULL DEFAULT 0,
        outage_since REAL, note TEXT NOT NULL DEFAULT '')""",
    "mc_runs": """CREATE TABLE IF NOT EXISTS mc_runs (
        id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, task_id INTEGER NOT NULL, agent TEXT NOT NULL,
        attempt INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'running', step TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '', tokens_in INTEGER NOT NULL DEFAULT 0, tokens_out INTEGER NOT NULL DEFAULT 0,
        cost REAL NOT NULL DEFAULT 0, error TEXT, started_at TEXT NOT NULL, heartbeat_at TEXT, finished_at TEXT)""",
    "mc_calls": """CREATE TABLE IF NOT EXISTS mc_calls (
        id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, tool TEXT NOT NULL, input TEXT NOT NULL,
        output TEXT NOT NULL DEFAULT '', ok INTEGER NOT NULL, ms INTEGER NOT NULL, created_at TEXT NOT NULL)""",
    "mc_handoffs": """CREATE TABLE IF NOT EXISTS mc_handoffs (
        id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, task_id INTEGER NOT NULL, run_id INTEGER,
        from_agent TEXT NOT NULL, to_agent TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
        sha256 TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN ('accepted','rejected')),
        reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)""",
    "mc_sources": """CREATE TABLE IF NOT EXISTS mc_sources (
        id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, task_id INTEGER NOT NULL, url TEXT NOT NULL,
        title TEXT NOT NULL, provider TEXT NOT NULL, published TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL,
        sha256 TEXT NOT NULL, flagged INTEGER NOT NULL DEFAULT 0, fetched_at TEXT NOT NULL,
        UNIQUE (session_id, url))""",
    "mc_artifacts": """CREATE TABLE IF NOT EXISTS mc_artifacts (
        id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, task_id INTEGER NOT NULL, kind TEXT NOT NULL,
        title TEXT NOT NULL, content TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, author TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'draft', review TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL)""",
    "mc_content": """CREATE TABLE IF NOT EXISTS mc_content (
        id INTEGER PRIMARY KEY, title TEXT NOT NULL, angle TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'idea' CHECK (state IN ('idea','in_progress','review','approved','rejected')),
        session_id INTEGER, artifact_id INTEGER, author TEXT NOT NULL, created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL)""",
    "mc_proposals": """CREATE TABLE IF NOT EXISTS mc_proposals (
        id INTEGER PRIMARY KEY, session_id INTEGER, agent TEXT NOT NULL, title TEXT NOT NULL, rationale TEXT NOT NULL,
        change TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'proposed'
          CHECK (state IN ('proposed','accepted','rejected')),
        goal_id INTEGER, decided_by TEXT, created_at TEXT NOT NULL, decided_at TEXT)""",
    "mc_memory": """CREATE TABLE IF NOT EXISTS mc_memory (
        id INTEGER PRIMARY KEY, scope TEXT NOT NULL, text TEXT NOT NULL, origin TEXT NOT NULL,
        session_id INTEGER, created_at TEXT NOT NULL)""",
    "mc_agents": """CREATE TABLE IF NOT EXISTS mc_agents (
        agent TEXT PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)""",
    "mc_schedules": """CREATE TABLE IF NOT EXISTS mc_schedules (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, agent TEXT NOT NULL, spec TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}', enabled INTEGER NOT NULL DEFAULT 0, next_run REAL, last_run REAL,
        last_state TEXT NOT NULL DEFAULT '')""",
    "mc_health": """CREATE TABLE IF NOT EXISTS mc_health (
        component TEXT PRIMARY KEY, ok INTEGER NOT NULL, detail TEXT NOT NULL, ms INTEGER NOT NULL,
        changed_at TEXT NOT NULL, checked_at TEXT NOT NULL)""",
    "mc_actions": """CREATE TABLE IF NOT EXISTS mc_actions (
        id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, approval_id INTEGER NOT NULL, idx INTEGER NOT NULL,
        kind TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'approved'
          CHECK (state IN ('approved','applying','applied','failed','unknown')),
        result TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL, UNIQUE (approval_id, idx))""",
    "mc_outbox": """CREATE TABLE IF NOT EXISTS mc_outbox (
        id INTEGER PRIMARY KEY, dedupe TEXT NOT NULL UNIQUE, session_id INTEGER, text TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','held','sending','sent','failed','unknown')),
        attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0, error TEXT,
        created_at TEXT NOT NULL, sent_at TEXT)""",
}
INDEXES = (
    "CREATE INDEX IF NOT EXISTS mc_tasks_session ON mc_tasks(session_id)",
    "CREATE INDEX IF NOT EXISTS mc_runs_task ON mc_runs(task_id)",
    "CREATE INDEX IF NOT EXISTS mc_runs_session ON mc_runs(session_id)",
    "CREATE INDEX IF NOT EXISTS mc_calls_run ON mc_calls(run_id)",
    "CREATE INDEX IF NOT EXISTS mc_handoffs_session ON mc_handoffs(session_id)",
    "CREATE INDEX IF NOT EXISTS mc_goals_idem ON mc_goals(idem_key, state)",
)


def pending_changes(c: sqlite3.Connection) -> list[str]:
    have = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return [f"table {t}" for t in TABLES if t not in have]


def ensure(c: sqlite3.Connection) -> None:
    """Create whatever is missing. The caller owns the transaction; M1 and M2 schemas must exist."""
    for ddl in TABLES.values():
        c.execute(ddl)
    for ddl in INDEXES:
        c.execute(ddl)
    c.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('m3_applied','1')")
