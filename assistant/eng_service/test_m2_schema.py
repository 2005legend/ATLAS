"""Task 9: additive M2 schema, review-state guard, and the migration CLI."""
from __future__ import annotations

import sqlite3

import pytest

import app as eng
import m2_schema
import migrate_m2


def _legacy_db(tmp_path):
    path = tmp_path / "eng.db"
    c = sqlite3.connect(path, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.executescript(eng.SCHEMA)
    c.execute("PRAGMA foreign_keys=ON")
    return path, c


def _seed(c):
    ts = eng.now_iso()
    sid = c.execute("INSERT INTO sessions (title, repo, base_branch, created_at, updated_at)"
                    " VALUES ('s','demo','main',?,?)", (ts, ts)).lastrowid
    tid = c.execute("INSERT INTO tasks (session_id, objective, created_at, updated_at)"
                    " VALUES (?,?,?,?)", (sid, "work", ts, ts)).lastrowid
    return sid, tid


def test_schema_is_additive_and_idempotent(tmp_path):
    path, c = _legacy_db(tmp_path)
    sid, tid = _seed(c)
    assert "table executions" in m2_schema.pending_changes(c)
    m2_schema.ensure_m2_schema(c)
    m2_schema.ensure_m2_schema(c)

    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"executions", "engineering_artifacts", "schema_meta"} <= tables
    cols = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
    assert {"review_state", "reviewed_by", "reviewed_at", "execution_id"} <= cols
    assert m2_schema.pending_changes(c) == []

    task = dict(c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())
    assert task["review_state"] == "none"
    assert c.execute("SELECT value FROM schema_meta WHERE key='m2_applied'").fetchone()[0] == "1"


def test_review_state_guard_rejects_unknown_values(tmp_path):
    path, c = _legacy_db(tmp_path)
    _sid, tid = _seed(c)
    m2_schema.ensure_m2_schema(c)
    c.execute("UPDATE tasks SET review_state='pending' WHERE id=?", (tid,))
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE tasks SET review_state='bogus' WHERE id=?", (tid,))


def test_executions_foreign_keys_and_unique_job_id(tmp_path):
    path, c = _legacy_db(tmp_path)
    sid, tid = _seed(c)
    m2_schema.ensure_m2_schema(c)
    ts = eng.now_iso()
    c.execute("INSERT INTO executions (session_id, task_id, job_id, workspace_key, repo_key,"
              " base_branch, role, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
              (sid, tid, "eng-aaaaaaaaaaaaaaaa", "eng-aaaaaaaaaaaaaaaa", "atlas", "main",
               "engineer", "queued", ts, ts))
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO executions (session_id, task_id, job_id, workspace_key, repo_key,"
                  " base_branch, role, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (sid, tid, "eng-aaaaaaaaaaaaaaaa", "x", "atlas", "main", "engineer", "queued", ts, ts))


def test_migration_cli_check_then_apply_makes_a_backup(tmp_path):
    path, c = _legacy_db(tmp_path)
    _seed(c)
    c.close()
    backup = tmp_path / "backups"

    assert migrate_m2.main(["--db", str(path), "--check"]) == 0
    check = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    assert "table executions" in m2_schema.pending_changes(check)
    check.close()

    assert migrate_m2.main(["--db", str(path), "--backup-dir", str(backup), "--apply"]) == 0
    assert list(backup.glob("pre-m2-*.db"))
    after = sqlite3.connect(path)
    assert m2_schema.pending_changes(after) == []
    assert after.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    after.close()
