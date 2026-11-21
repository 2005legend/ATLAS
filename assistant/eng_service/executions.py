"""Execution lifecycle on VM 1: submit, map bridge terminal states, review separation, reconcile.

The central rule (M2): a successful DSH run means the work was *executed*, not *accepted*. Exit 0
leaves the task `running` with `review_state='pending'` and no lease; only `record_review` moves it
to `done` or `failed`. All functions take an open connection and a caller-owned transaction.
"""
from __future__ import annotations

import os
import sqlite3
import time
from typing import Any

import bridge_client

REPO_KEY = os.environ.get("ENG_REPO_KEY", "atlas")
EXEC_STATES = ("queued", "running", "completed", "failed", "timed_out", "cancelled", "interrupted", "lost")
TERMINAL_STATES = ("completed", "failed", "timed_out", "cancelled", "interrupted", "lost")
BRIDGE_TERMINAL = {"completed", "failed", "timed_out", "cancelled", "interrupted"}
INFLIGHT_BRIDGE = {"queued", "starting", "running"}


def _app():
    import app  # lazy: app owns the M1 schema and imports this module at startup
    return app


def _require_schema(c: sqlite3.Connection) -> None:
    cols = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
    table = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='executions'").fetchone()
    if "review_state" not in cols or "execution_id" not in cols or table is None:
        raise RuntimeError("M2 schema is not applied; run migrate_m2.py or ensure_m2_schema first")


def _execution(c: sqlite3.Connection, execution: Any) -> sqlite3.Row:
    eid = execution["id"] if isinstance(execution, (sqlite3.Row, dict)) else int(execution)
    row = c.execute("SELECT * FROM executions WHERE id=?", (eid,)).fetchone()
    if row is None:
        raise ValueError(f"execution {eid} not found")
    return row


def _inflight(task: sqlite3.Row) -> bool:
    return task["state"] in ("claimed", "running")


def get_execution(c: sqlite3.Connection, eid: int) -> sqlite3.Row:
    return _execution(c, eid)


def latest_execution(c: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
    return c.execute("SELECT * FROM executions WHERE task_id=? ORDER BY id DESC LIMIT 1",
                     (task_id,)).fetchone()


def branch_name(session_id: int, task_id: int, attempt: int) -> str:
    return f"eng/s{session_id}-t{task_id}-a{attempt}"


def submission_spec(c: sqlite3.Connection, execution: Any) -> dict:
    """Everything the bridge needs, derived from immutable task/session fields."""
    task = c.execute("SELECT * FROM tasks WHERE id=?", (execution["task_id"],)).fetchone()
    if task is None:
        raise ValueError(f"task {execution['task_id']} not found")
    attempt = int(task["attempts"]) or 1
    return {"task_id": int(execution["task_id"]), "attempt": attempt,
            "session_id": int(execution["session_id"]),
            "repo_key": execution["repo_key"], "base_branch": execution["base_branch"],
            "base_commit": execution["base_commit"],
            "branch": branch_name(execution["session_id"], execution["task_id"], attempt),
            "prompt": task["objective"],
            "timeout_s": max(30, min(int(task["timeout_s"]), 7200))}


def start_execution(c: sqlite3.Connection, task_id: int, actor: str = "atlas-eng", *,
                    repo_key: str | None = None, base_branch: str | None = None,
                    base_commit: str | None = None) -> sqlite3.Row:
    """Queue one execution for a ready task. Never talks to the bridge: that is the poller's job."""
    _require_schema(c)
    app = _app()
    task = app.get_task_row(c, task_id)
    session = app.get_session_row(c, task["session_id"])
    if session["state"] == "cancelled":
        raise app.HTTPException(409, "session is cancelled")
    if task["state"] != "ready":
        raise app.HTTPException(409, f"task {task_id} is {task['state']}; only a ready task can be executed")

    attempt = int(task["attempts"]) + 1
    job = bridge_client.job_id_for(task_id, attempt)
    existing = c.execute("SELECT * FROM executions WHERE job_id=?", (job,)).fetchone()
    if existing is not None:
        return existing

    repo = (repo_key or REPO_KEY).strip()
    base = (base_branch or session["base_branch"] or "main").strip()
    ref = branch_name(session["id"], task_id, attempt)
    ts = app.now_iso()
    claimed = c.execute(
        "UPDATE tasks SET state='running', claimed_by=?, claim_token=NULL, claim_expires_at=NULL,"
        " attempts=?, updated_at=? WHERE id=? AND state='ready'",
        (actor, attempt, ts, task_id)).rowcount
    if claimed != 1:
        raise app.HTTPException(409, f"task {task_id} changed state while starting")
    eid = c.execute(
        "INSERT INTO executions (session_id, task_id, job_id, workspace_key, repo_key, base_branch,"
        " base_commit, role, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?, 'queued', ?, ?)",
        (task["session_id"], task_id, job, job, repo, base, base_commit, task["role"], ts, ts)).lastrowid
    c.execute("UPDATE tasks SET execution_id=? WHERE id=?", (eid, task_id))
    app.add_event(c, task["session_id"], "execution.queued", actor,
                  {"execution_id": eid, "task_id": task_id, "job_id": job, "attempt": attempt,
                   "repo_key": repo, "base_branch": base, "branch": ref})
    return _execution(c, eid)


def mark_started(c: sqlite3.Connection, execution: sqlite3.Row) -> None:
    app = _app()
    ts = app.now_iso()
    changed = c.execute(
        "UPDATE executions SET state='running', started_at=COALESCE(started_at,?), updated_at=?"
        " WHERE id=? AND state='queued'", (ts, ts, execution["id"])).rowcount
    if changed:
        app.add_event(c, execution["session_id"], "execution.started", "bridge",
                      {"execution_id": execution["id"], "task_id": execution["task_id"],
                       "job_id": execution["job_id"]})


def apply_terminal(c: sqlite3.Connection, execution: Any, bridge_state: str,
                   exit_code: int | None = None, error: str | None = None) -> sqlite3.Row:
    """Record a bridge terminal state exactly once and apply the task mapping from spec §6.5."""
    _require_schema(c)
    if bridge_state not in TERMINAL_STATES:
        raise ValueError(f"not a terminal state: {bridge_state!r}")
    ex = _execution(c, execution)
    if ex["state"] in TERMINAL_STATES:
        return ex
    app = _app()
    task = app.get_task_row(c, ex["task_id"])
    ts = app.now_iso()
    message = app.scrub(error) if error else None
    if bridge_state == "completed":
        message = None

    c.execute("UPDATE executions SET state=?, exit_code=?, error=?, finished_at=?, updated_at=? WHERE id=?",
              (bridge_state, exit_code, message, ts, ts, ex["id"]))

    if bridge_state == "completed":
        changed = c.execute(
            "UPDATE tasks SET review_state='pending', claim_token=NULL, claim_expires_at=NULL,"
            " updated_at=? WHERE id=? AND state='running'", (ts, task["id"])).rowcount
        event = {"execution_id": ex["id"], "task_id": task["id"], "job_id": ex["job_id"],
                 "exit_code": exit_code}
        app.add_event(c, ex["session_id"], "execution.completed", "bridge", event)
        if changed:
            app.add_event(c, ex["session_id"], "task.review_pending", "bridge",
                          {"task_id": task["id"], "execution_id": ex["id"]})
    elif bridge_state == "failed":
        if _inflight(task):
            app._fail_task(c, task, message or f"execution failed (exit {exit_code})", "bridge")
        app.add_event(c, ex["session_id"], "execution.failed", "bridge",
                      {"execution_id": ex["id"], "task_id": task["id"], "exit_code": exit_code,
                       "error": message})
    elif bridge_state == "timed_out":
        if _inflight(task):
            app._fail_task(c, task, "execution timed out", "bridge")
        app.add_event(c, ex["session_id"], "execution.timed_out", "bridge",
                      {"execution_id": ex["id"], "task_id": task["id"], "exit_code": exit_code})
    elif bridge_state == "cancelled":
        if task["state"] not in app.TERMINAL and task["state"] != "interrupted":
            reason = message or "execution cancelled"
            c.execute("UPDATE tasks SET state='cancelled', error=?, claim_token=NULL, claim_expires_at=NULL,"
                      " finished_at=?, updated_at=? WHERE id=?", (reason, ts, ts, task["id"]))
            app.add_event(c, ex["session_id"], "task.cancelled", "bridge",
                          {"task_id": task["id"], "reason": reason, "from": task["state"]})
            app._cancel_dependents(c, task["id"], f"upstream task {task['id']} was cancelled")
        app.add_event(c, ex["session_id"], "execution.cancelled", "bridge",
                      {"execution_id": ex["id"], "task_id": task["id"]})
    else:  # interrupted / lost: never cascade, dependents stay blocked forever
        if task["state"] not in app.TERMINAL and task["state"] != "interrupted":
            c.execute("UPDATE tasks SET state='interrupted', error=?, claim_token=NULL, claim_expires_at=NULL,"
                      " finished_at=?, updated_at=? WHERE id=?",
                      (message or f"execution {bridge_state}", ts, ts, task["id"]))
            app.add_event(c, ex["session_id"], "task.interrupted", "bridge",
                          {"task_id": task["id"], "from": task["state"]})
        app.add_event(c, ex["session_id"], f"execution.{bridge_state}", "bridge",
                      {"execution_id": ex["id"], "task_id": task["id"], "error": message})
    return _execution(c, ex["id"])


def record_review(c: sqlite3.Connection, task_id: int, decision: str, actor: str) -> sqlite3.Row:
    """The only transition out of review. Internal in M2; M3 will expose it over HTTP."""
    _require_schema(c)
    if decision not in ("approved", "rejected"):
        raise ValueError(f"unknown review decision: {decision!r}")
    app = _app()
    task = app.get_task_row(c, task_id)
    if task["state"] != "running" or task["review_state"] != "pending":
        raise app.HTTPException(409, f"task {task_id} is not awaiting review")
    who = app.scrub(actor)
    ts = app.now_iso()
    if decision == "approved":
        c.execute("UPDATE tasks SET state='done', review_state='approved', reviewed_by=?, reviewed_at=?,"
                  " claim_token=NULL, claim_expires_at=NULL, finished_at=?, updated_at=? WHERE id=?",
                  (who, ts, ts, ts, task_id))
        app.add_event(c, task["session_id"], "task.reviewed", actor,
                      {"task_id": task_id, "decision": "approved"})
        app._unblock_dependents(c, task_id)
    else:
        app._fail_task(c, task, f"review rejected by {actor}", actor)
        c.execute("UPDATE tasks SET review_state='rejected', reviewed_by=?, reviewed_at=? WHERE id=?",
                  (who, ts, task_id))
        app.add_event(c, task["session_id"], "task.reviewed", actor,
                      {"task_id": task_id, "decision": "rejected"})
    return app.get_task_row(c, task_id)


RECONCILE_BUDGET_S = 15.0


def _fetch_view(bridge, ex) -> tuple[str, dict | None]:
    """('view', job view) | ('lost', None) | ('down', None). Uses the short-budget call when the client
    has one, so an unreachable bridge costs seconds, not retries x timeout."""
    ask = getattr(bridge, "quick_status", None) or bridge.status
    try:
        return "view", ask(ex["job_id"])
    except bridge_client.BridgeNotFound:
        return "lost", None
    except bridge_client.BridgeUnavailable:  # includes BridgeAuthError: an outage, never a verdict
        return "down", None


def _apply_view(c: sqlite3.Connection, ex: Any, kind: str, view: dict | None) -> int:
    if kind == "lost":
        apply_terminal(c, ex, "lost", error="bridge has no record of this job")
        return 1
    state = (view or {}).get("state")
    if state in BRIDGE_TERMINAL:
        apply_terminal(c, ex, state, exit_code=view.get("exit_code"), error=view.get("error"))
        return 1
    if state == "running" and ex["state"] == "queued":
        mark_started(c, ex)
        return 1
    return 0


def reconcile_startup(c: sqlite3.Connection, bridge: bridge_client.BridgeClient) -> int:
    """Ask the bridge about every execution that was in flight, inside the caller's transaction. The first
    sign that the bridge is down ends the pass (the rest is left for the poller): a bridge we cannot reach
    is never guessed about and never resubmitted. Prefer reconcile_startup_live at service start."""
    _require_schema(c)
    acted = 0
    rows = c.execute("SELECT * FROM executions WHERE state IN ('queued','running') ORDER BY id").fetchall()
    for ex in rows:
        kind, view = _fetch_view(bridge, ex)
        if kind == "down":
            break
        acted += _apply_view(c, ex, kind, view)
    return acted


def reconcile_startup_live(bridge, read, tx, budget_s: float = RECONCILE_BUDGET_S) -> int:
    """Startup reconciliation that never holds the database write lock while waiting for the network:
    the in-flight executions are read first, each bridge answer is fetched with no transaction open, and
    each result is applied in its own short transaction. Stops at the first outage or when `budget_s`
    seconds are used up; whatever is left is picked up by the poller."""
    with read() as c:
        _require_schema(c)
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM executions WHERE state IN ('queued','running') ORDER BY id").fetchall()]
    deadline = time.monotonic() + budget_s
    acted = 0
    for ex in rows:
        if time.monotonic() >= deadline:
            break
        kind, view = _fetch_view(bridge, ex)
        if kind == "down":
            break
        with tx() as c:
            fresh = c.execute("SELECT * FROM executions WHERE id=?", (ex["id"],)).fetchone()
            if fresh is None or fresh["state"] not in ("queued", "running"):
                continue
            acted += _apply_view(c, fresh, kind, view)
    return acted
