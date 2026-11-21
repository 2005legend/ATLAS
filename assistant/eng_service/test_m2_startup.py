"""Task 15: restart-safe startup — reconcile with the bridge, then interrupt leftovers."""
from __future__ import annotations

import sqlite3

import pytest

import app as eng
import bridge_client
import m2_schema
import streaming


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = tmp_path / "eng.db"
    monkeypatch.setattr(eng, "DB_PATH", path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(eng.SCHEMA)
    conn.execute("PRAGMA foreign_keys=ON")
    m2_schema.ensure_m2_schema(conn)
    yield conn
    conn.close()
    eng._bridge = None
    eng._poller = None


def _seed(c, job, *, ex_state="queued", task_state="running", review_state="none"):
    ts = eng.now_iso()
    sid = c.execute("INSERT INTO sessions (title, repo, base_branch, created_at, updated_at)"
                    " VALUES ('s','demo','main',?,?)", (ts, ts)).lastrowid
    tid = c.execute("INSERT INTO tasks (session_id, objective, state, review_state, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?)", (sid, "work", task_state, review_state, ts, ts)).lastrowid
    eid = c.execute(
        "INSERT INTO executions (session_id, task_id, job_id, workspace_key, repo_key, base_branch,"
        " role, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (sid, tid, job, job, "atlas", "main", "engineer", ex_state, ts, ts)).lastrowid
    c.execute("UPDATE tasks SET execution_id=? WHERE id=?", (eid, tid))
    return sid, tid, eid


def _state(c, table, row_id):
    return dict(c.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone())


def _types(c, sid):
    return [r[0] for r in c.execute("SELECT type FROM events WHERE session_id=? ORDER BY seq", (sid,))]


class FakeBridge:
    def __init__(self, views=None, error=None):
        self.views = views or {}
        self.error = error
        self.calls = []

    def status(self, job_id):
        self.calls.append(job_id)
        if self.error:
            raise self.error
        view = self.views.get(job_id)
        if view is None:
            raise bridge_client.BridgeNotFound(404, "no such job")
        return view

    def close(self):
        pass


def test_reconcile_marks_missing_job_lost_and_reattaches_running(db):
    sid_a, tid_a, eid_a = _seed(db, "eng-" + "a" * 16)
    sid_b, tid_b, eid_b = _seed(db, "eng-" + "b" * 16, ex_state="running")
    bridge = FakeBridge({"eng-" + "b" * 16: {"state": "running"}})

    poller = eng.startup_sequence(bridge=bridge)

    assert isinstance(poller, streaming.Poller) and poller.bridge is bridge
    assert _state(db, "executions", eid_a)["state"] == "lost"
    assert _state(db, "tasks", tid_a)["state"] == "interrupted"
    assert _state(db, "executions", eid_b)["state"] == "running"
    assert _state(db, "tasks", tid_b)["state"] == "running"
    assert bridge.calls == ["eng-" + "a" * 16, "eng-" + "b" * 16]
    assert "task.interrupted" in _types(db, sid_a)


def test_review_pending_survives_restart_with_no_interrupt(db):
    sid, tid, eid = _seed(db, "eng-" + "c" * 16, ex_state="running", review_state="pending")
    eng.startup_sequence(bridge=FakeBridge({"eng-" + "c" * 16: {"state": "completed", "exit_code": 0}}))

    task = _state(db, "tasks", tid)
    assert task["state"] == "running" and task["review_state"] == "pending"
    assert task["finished_at"] is None
    assert "task.interrupted" not in _types(db, sid)
    assert "task.review_pending" in _types(db, sid)


def test_confirmed_running_execution_is_reattached_not_interrupted(db):
    sid, tid, eid = _seed(db, "eng-" + "d" * 16)
    eng.startup_sequence(bridge=FakeBridge({"eng-" + "d" * 16: {"state": "running"}}))

    assert _state(db, "executions", eid)["state"] == "running"
    assert _state(db, "tasks", tid)["state"] == "running"
    assert _state(db, "executions", eid)["started_at"] is not None
    assert "execution.started" in _types(db, sid)
    assert "task.interrupted" not in _types(db, sid)


def test_bridge_unavailable_changes_nothing_and_never_resubmits(db):
    sid, tid, eid = _seed(db, "eng-" + "e" * 16)
    bridge = FakeBridge(error=bridge_client.BridgeUnavailable(0, "down"))
    eng.startup_sequence(bridge=bridge)

    assert _state(db, "executions", eid)["state"] == "queued"
    assert _state(db, "tasks", tid)["state"] == "running"
    assert not [t for t in _types(db, sid) if t.startswith("task.") and t != "task.created"]
    assert bridge.calls == ["eng-" + "e" * 16]


def test_startup_without_bridge_keeps_m1_interrupt_behavior(db):
    ts = eng.now_iso()
    sid = db.execute("INSERT INTO sessions (title, repo, base_branch, created_at, updated_at)"
                     " VALUES ('s','demo','main',?,?)", (ts, ts)).lastrowid
    tid = db.execute("INSERT INTO tasks (session_id, objective, state, claim_token, created_at, updated_at)"
                     " VALUES (?,?,?,?,?,?)", (sid, "work", "claimed", "tok", ts, ts)).lastrowid

    poller = eng.startup_sequence(bridge=None)

    assert poller is None
    assert _state(db, "tasks", tid)["state"] == "interrupted"
    assert "task.interrupted" in _types(db, sid)


def test_bridge_factory_failure_still_interrupts(db, monkeypatch):
    sid, tid, eid = _seed(db, "eng-" + "f" * 16)
    monkeypatch.setattr(bridge_client, "configured", lambda environ=None: True)

    def boom(environ=None):
        raise bridge_client.BridgeUnavailable(0, "no token")

    monkeypatch.setattr(bridge_client, "client_from_env", boom)
    poller = eng.startup_sequence()

    assert poller is None
    assert _state(db, "executions", eid)["state"] == "queued"
    assert _state(db, "tasks", tid)["state"] == "running"


def test_poller_honors_interval_environment(db, monkeypatch):
    monkeypatch.setenv("ENG_POLL_INTERVAL_S", "7.5")
    monkeypatch.setenv("ENG_DIFF_INTERVAL_S", "11")
    poller = eng.startup_sequence(bridge=FakeBridge())

    assert poller.interval == 7.5 and poller.diff_interval == 11.0


@pytest.mark.parametrize("value", ["nonsense", "0", "-3"])
def test_bad_interval_environment_falls_back_to_defaults(db, monkeypatch, value):
    monkeypatch.setenv("ENG_POLL_INTERVAL_S", value)
    monkeypatch.setenv("ENG_DIFF_INTERVAL_S", value)
    poller = eng.startup_sequence(bridge=FakeBridge())

    assert poller.interval == 2.0 and poller.diff_interval == 5.0
