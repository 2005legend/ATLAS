"""Task 11: execution lifecycle, review separation, and restart reconciliation.

These are unit tests against a private database: every helper takes an open connection and a
caller-owned transaction, so nothing here depends on the HTTP app or the global ENG_ROOT.
"""
from __future__ import annotations

import contextlib
import sqlite3

import pytest
from fastapi import HTTPException

import app as eng
import bridge_client
import executions
import m2_schema


@pytest.fixture()
def db(tmp_path):
    conn = sqlite3.connect(tmp_path / "eng.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(eng.SCHEMA)
    conn.execute("PRAGMA foreign_keys=ON")
    m2_schema.ensure_m2_schema(conn)
    yield conn
    conn.close()


@contextlib.contextmanager
def locked(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _session(c, title="s", base_branch="main"):
    ts = eng.now_iso()
    return c.execute("INSERT INTO sessions (title, repo, base_branch, created_at, updated_at)"
                     " VALUES (?,?,?,?,?)", (title, "demo", base_branch, ts, ts)).lastrowid


def _task(c, sid, objective="work", depends_on=()):
    ts = eng.now_iso()
    deps = sorted(set(depends_on))
    state = "ready" if not deps else "pending"
    tid = c.execute("INSERT INTO tasks (session_id, objective, state, created_at, updated_at)"
                    " VALUES (?,?,?,?,?)", (sid, objective, state, ts, ts)).lastrowid
    for dep in deps:
        c.execute("INSERT INTO task_deps (task_id, depends_on, created_at) VALUES (?,?,?)", (tid, dep, ts))
    return tid


def _row(c, table, row_id):
    return dict(c.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone())


def _events(c, sid):
    return [dict(r, payload=eng.json.loads(r["payload"]))
            for r in c.execute("SELECT * FROM events WHERE session_id=? ORDER BY seq", (sid,))]


def _types(c, sid):
    return [e["type"] for e in _events(c, sid)]


# ---------- start ----------
def test_start_execution_from_ready_task(db):
    sid = _session(db)
    tid = _task(db, sid)
    with locked(db):
        ex = executions.start_execution(db, tid, "atlas-eng")
    ex = dict(ex)
    task = _row(db, "tasks", tid)
    assert ex["state"] == "queued"
    assert ex["job_id"] == bridge_client.job_id_for(tid, 1)
    assert ex["workspace_key"] == ex["job_id"]
    assert ex["repo_key"] == executions.REPO_KEY
    assert ex["base_branch"] == "main"
    assert ex["role"] == "engineer"
    assert task["state"] == "running" and task["claimed_by"] == "atlas-eng"
    assert task["claim_token"] is None and task["claim_expires_at"] is None
    assert task["execution_id"] == ex["id"] and task["attempts"] == 1
    assert task["review_state"] == "none"
    assert _types(db, sid) == ["execution.queued"]


def test_start_execution_requires_ready_state(db):
    sid = _session(db)
    a = _task(db, sid)
    b = _task(db, sid, depends_on=(a,))
    with locked(db):
        with pytest.raises(HTTPException) as info:
            executions.start_execution(db, b)
    assert info.value.status_code == 409
    with locked(db):
        executions.start_execution(db, a)
    with locked(db):
        with pytest.raises(HTTPException):
            executions.start_execution(db, a)  # already running


def test_start_execution_refuses_a_cancelled_session(db):
    sid = _session(db)
    tid = _task(db, sid)
    db.execute("UPDATE sessions SET state='cancelled' WHERE id=?", (sid,))
    with locked(db):
        with pytest.raises(HTTPException):
            executions.start_execution(db, tid)


# ---------- mapping ----------
def test_completed_keeps_task_running_with_pending_review(db):
    sid = _session(db)
    a = _task(db, sid)
    b = _task(db, sid, depends_on=(a,))
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        done = executions.apply_terminal(db, ex["id"], "completed", exit_code=0)
    done = dict(done)
    task, dep = _row(db, "tasks", a), _row(db, "tasks", b)
    assert done["state"] == "completed" and done["exit_code"] == 0 and done["finished_at"]
    assert task["state"] == "running"
    assert task["review_state"] == "pending"
    assert task["claim_token"] is None and task["claim_expires_at"] is None
    assert task["claimed_by"] == "atlas-eng"
    assert task["finished_at"] is None
    assert dep["state"] == "pending"
    assert {"execution.completed", "task.review_pending"} <= set(_types(db, sid))


def test_review_pending_task_is_never_requeued_or_interrupted(db):
    sid = _session(db)
    a = _task(db, sid)
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        executions.apply_terminal(db, ex["id"], "completed", exit_code=0)
    with locked(db):
        eng._requeue_expired(db)
        interrupted = eng.interrupt_inflight(db)
    task = _row(db, "tasks", a)
    assert interrupted == 0
    assert task["state"] == "running" and task["review_state"] == "pending"


def test_approved_review_completes_task_and_unblocks(db):
    sid = _session(db)
    a = _task(db, sid)
    b = _task(db, sid, depends_on=(a,))
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        executions.apply_terminal(db, ex["id"], "completed", exit_code=0)
    with locked(db):
        reviewed = executions.record_review(db, a, "approved", "sid")
    task, dep = _row(db, "tasks", a), _row(db, "tasks", b)
    assert reviewed["state"] == "done" and reviewed["review_state"] == "approved"
    assert task["state"] == "done" and task["reviewed_by"] == "sid" and task["finished_at"]
    assert dep["state"] == "ready"
    types = _types(db, sid)
    assert "task.reviewed" in types and "task.ready" in types


def test_rejected_review_fails_and_cascades(db):
    sid = _session(db)
    a = _task(db, sid)
    b = _task(db, sid, depends_on=(a,))
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        executions.apply_terminal(db, ex["id"], "completed", exit_code=0)
    with locked(db):
        executions.record_review(db, a, "rejected", "sid")
    task, dep = _row(db, "tasks", a), _row(db, "tasks", b)
    assert task["state"] == "failed" and task["review_state"] == "rejected"
    assert dep["state"] == "cancelled"
    reviewed = [e for e in _events(db, sid) if e["type"] == "task.reviewed"]
    assert reviewed and reviewed[0]["payload"]["decision"] == "rejected"


def test_record_review_only_from_running_pending(db):
    sid = _session(db)
    a = _task(db, sid)  # ready
    b = _task(db, sid)  # ready
    with locked(db):
        executions.start_execution(db, b)
    with locked(db):
        with pytest.raises(HTTPException):
            executions.record_review(db, a, "approved", "sid")  # not running
    with locked(db):
        with pytest.raises(HTTPException):
            executions.record_review(db, b, "approved", "sid")  # running but review_state none
    with locked(db):
        with pytest.raises(ValueError):
            executions.record_review(db, b, "maybe", "sid")


def test_failed_mapping_fails_task_and_cancels_dependents(db):
    sid = _session(db)
    a = _task(db, sid)
    b = _task(db, sid, depends_on=(a,))
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        failed = executions.apply_terminal(db, ex["id"], "failed", exit_code=2, error="boom")
    assert failed["state"] == "failed" and failed["error"] == "boom"
    task, dep = _row(db, "tasks", a), _row(db, "tasks", b)
    assert task["state"] == "failed" and task["error"] == "boom"
    assert dep["state"] == "cancelled"
    assert "execution.failed" in _types(db, sid)


def test_timed_out_mapping_fails_task(db):
    sid = _session(db)
    a = _task(db, sid)
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        executions.apply_terminal(db, ex["id"], "timed_out", exit_code=124,
                                  error="exceeded timeout of 60 s")
    task = _row(db, "tasks", a)
    assert task["state"] == "failed" and task["error"] == "execution timed out"
    assert "execution.timed_out" in _types(db, sid)


def test_cancelled_mapping_cancels_task_and_dependents(db):
    sid = _session(db)
    a = _task(db, sid)
    b = _task(db, sid, depends_on=(a,))
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        executions.apply_terminal(db, ex["id"], "cancelled", error="cancelled by request")
    task, dep = _row(db, "tasks", a), _row(db, "tasks", b)
    assert task["state"] == "cancelled" and dep["state"] == "cancelled"
    assert "execution.cancelled" in _types(db, sid)


@pytest.mark.parametrize("state,event", [("interrupted", "execution.interrupted"),
                                         ("lost", "execution.lost")])
def test_interrupted_and_lost_never_cancel_dependents(db, state, event):
    sid = _session(db)
    a = _task(db, sid)
    b = _task(db, sid, depends_on=(a,))
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        result = executions.apply_terminal(db, ex["id"], state, error="bridge restart")
    assert result["state"] == state
    task, dep = _row(db, "tasks", a), _row(db, "tasks", b)
    assert task["state"] == "interrupted"
    assert dep["state"] == "pending"  # blocked forever in M2, never cascaded
    assert event in _types(db, sid)
    with locked(db):
        with pytest.raises(HTTPException):
            executions.start_execution(db, a)  # never re-run


def test_terminal_is_idempotent_and_emits_once(db):
    sid = _session(db)
    a = _task(db, sid)
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        executions.apply_terminal(db, ex["id"], "failed", exit_code=1, error="first")
    before = _types(db, sid)
    with locked(db):
        again = executions.apply_terminal(db, ex["id"], "completed", exit_code=0)
    assert again["state"] == "failed" and again["exit_code"] == 1
    assert _types(db, sid) == before
    assert _row(db, "tasks", a)["state"] == "failed"


def test_unknown_bridge_state_is_rejected(db):
    sid = _session(db)
    a = _task(db, sid)
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        with pytest.raises(ValueError):
            executions.apply_terminal(db, ex["id"], "running", exit_code=0)


# ---------- reconciliation ----------
class FakeBridge:
    def __init__(self, views):
        self.views = views
        self.status_calls = []
        self.submit_calls = 0

    def status(self, job_id):
        self.status_calls.append(job_id)
        value = self.views.get(job_id)
        if isinstance(value, Exception):
            raise value
        return value

    def submit(self, spec):
        self.submit_calls += 1
        raise AssertionError("reconciliation must never resubmit a job")


def test_reconcile_reattaches_running_and_maps_terminal_states(db):
    sid = _session(db)
    running = _task(db, sid, "running one")
    completed = _task(db, sid, "completed one")
    failed = _task(db, sid, "failed one")
    missing = _task(db, sid, "missing one")
    unavailable = _task(db, sid, "unavailable one")
    child = _task(db, sid, "blocked child", depends_on=(completed,))
    started = {}
    with locked(db):
        for tid in (running, completed, failed, missing, unavailable):
            started[tid] = dict(executions.start_execution(db, tid))
    views = {
        started[running]["job_id"]: {"state": "running"},
        started[completed]["job_id"]: {"state": "completed", "exit_code": 0},
        started[failed]["job_id"]: {"state": "failed", "exit_code": 3, "error": "dsh exited with code 3"},
        started[missing]["job_id"]: bridge_client.BridgeNotFound(404, "job not found"),
        started[unavailable]["job_id"]: bridge_client.BridgeUnavailable(0, "connection refused"),
    }
    bridge = FakeBridge(views)
    with locked(db):
        touched = executions.reconcile_startup(db, bridge)

    assert touched == 4
    assert bridge.submit_calls == 0
    ex_running = _row(db, "executions", started[running]["id"])
    assert ex_running["state"] == "running" and ex_running["started_at"]
    assert _row(db, "tasks", running)["state"] == "running"

    ex_completed = _row(db, "executions", started[completed]["id"])
    task_completed = _row(db, "tasks", completed)
    assert ex_completed["state"] == "completed"
    assert task_completed["state"] == "running" and task_completed["review_state"] == "pending"
    assert _row(db, "tasks", child)["state"] == "pending"

    assert _row(db, "executions", started[failed]["id"])["state"] == "failed"
    assert _row(db, "tasks", failed)["state"] == "failed"

    assert _row(db, "executions", started[missing]["id"])["state"] == "lost"
    assert _row(db, "tasks", missing)["state"] == "interrupted"

    # Bridge unreachable: unchanged, not interrupted, not resubmitted.
    ex_unavailable = _row(db, "executions", started[unavailable]["id"])
    assert ex_unavailable["state"] == "queued"
    assert _row(db, "tasks", unavailable)["state"] == "running"
    with locked(db):
        assert eng.interrupt_inflight(db) == 0


def test_reconcile_does_not_touch_terminal_executions(db):
    sid = _session(db)
    a = _task(db, sid)
    with locked(db):
        ex = executions.start_execution(db, a)
    with locked(db):
        executions.apply_terminal(db, ex["id"], "completed", exit_code=0)
    bridge = FakeBridge({ex["job_id"]: {"state": "running"}})
    with locked(db):
        assert executions.reconcile_startup(db, bridge) == 0
    assert bridge.status_calls == []
