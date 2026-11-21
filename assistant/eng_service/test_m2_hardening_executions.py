"""Hardening: reconciliation must not stall startup or hold the database write lock."""
from __future__ import annotations

import contextlib
import sqlite3

import bridge_client
import executions
from test_m2_executions import FakeBridge, _row, _session, _task, db, locked  # noqa: F401


class QuickBridge(FakeBridge):
    def __init__(self, views):
        super().__init__(views)
        self.quick_calls = []

    def quick_status(self, job_id):
        self.quick_calls.append(job_id)
        return FakeBridge.status(self, job_id)


class ProbeBridge(FakeBridge):
    """Tries to take the database write lock from another connection while 'talking to the bridge'."""

    def __init__(self, views, path):
        super().__init__(views)
        self.path = path
        self.lock_errors = []

    def status(self, job_id):
        other = sqlite3.connect(self.path, timeout=0.2, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        except sqlite3.OperationalError as exc:
            self.lock_errors.append(str(exc))
        finally:
            other.close()
        return super().status(job_id)


def _three(db):
    sid = _session(db)
    tasks = [_task(db, sid, f"t{i}") for i in range(3)]
    with locked(db):
        return sid, [dict(executions.start_execution(db, t)) for t in tasks]


def _live(db):
    return dict(read=lambda: contextlib.nullcontext(db), tx=lambda: locked(db))


def test_reconcile_stops_at_the_first_outage_and_leaves_the_rest_to_the_poller(db):
    sid, exs = _three(db)
    bridge = FakeBridge({exs[0]["job_id"]: bridge_client.BridgeUnavailable(0, "no route to host"),
                         exs[1]["job_id"]: {"state": "running"}, exs[2]["job_id"]: {"state": "running"}})
    with locked(db):
        assert executions.reconcile_startup(db, bridge) == 0
    assert bridge.status_calls == [exs[0]["job_id"]]                  # one call, not one per execution
    assert all(_row(db, "executions", e["id"])["state"] == "queued" for e in exs)


def test_reconcile_prefers_the_short_budget_status_call(db):
    sid, exs = _three(db)
    bridge = QuickBridge({e["job_id"]: {"state": "running"} for e in exs})
    with locked(db):
        assert executions.reconcile_startup(db, bridge) == 3
    assert bridge.status_calls == [e["job_id"] for e in exs] and len(bridge.quick_calls) == 3


def test_live_reconcile_applies_results_like_the_locked_version(db):
    sid = _session(db)
    done, gone, up = (_task(db, sid, n) for n in ("done", "gone", "up"))
    with locked(db):
        ex = {t: dict(executions.start_execution(db, t)) for t in (done, gone, up)}
    bridge = FakeBridge({ex[done]["job_id"]: {"state": "completed", "exit_code": 0},
                         ex[gone]["job_id"]: bridge_client.BridgeNotFound(404, "no such job"),
                         ex[up]["job_id"]: {"state": "running"}})
    assert executions.reconcile_startup_live(bridge, **_live(db)) == 3
    assert _row(db, "executions", ex[done]["id"])["state"] == "completed"
    assert _row(db, "tasks", done)["review_state"] == "pending"
    assert _row(db, "executions", ex[gone]["id"])["state"] == "lost" and _row(db, "tasks", gone)["state"] == "interrupted"
    assert _row(db, "executions", ex[up]["id"])["state"] == "running"
    assert bridge.submit_calls == 0


def test_live_reconcile_holds_no_write_lock_while_waiting_for_the_bridge(db):
    sid, exs = _three(db)
    path = db.execute("PRAGMA database_list").fetchone()[2]
    bridge = ProbeBridge({e["job_id"]: {"state": "running"} for e in exs}, path)
    assert executions.reconcile_startup_live(bridge, **_live(db)) == 3
    assert bridge.lock_errors == []                       # the locked version would fail every probe here


def test_the_locked_version_does_hold_the_lock(db):
    """Control for the test above: proves the probe really detects a held write lock."""
    sid, exs = _three(db)
    path = db.execute("PRAGMA database_list").fetchone()[2]
    bridge = ProbeBridge({e["job_id"]: {"state": "running"} for e in exs}, path)
    with locked(db):
        executions.reconcile_startup(db, bridge)
    assert len(bridge.lock_errors) == 3


def test_live_reconcile_stops_at_the_first_outage_and_honours_its_time_budget(db):
    sid, exs = _three(db)
    bridge = FakeBridge({exs[0]["job_id"]: bridge_client.BridgeAuthError(401, "credentials rejected"),
                         exs[1]["job_id"]: {"state": "running"}})
    assert executions.reconcile_startup_live(bridge, **_live(db)) == 0
    assert bridge.status_calls == [exs[0]["job_id"]]
    quiet = FakeBridge({})
    assert executions.reconcile_startup_live(quiet, budget_s=0, **_live(db)) == 0
    assert quiet.status_calls == []
