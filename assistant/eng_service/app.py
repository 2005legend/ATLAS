"""Engineering-orchestration service: sessions, task graph, agents, approvals, events.

Separate from the personal-assistant service: its own database (/data/eng/eng.db) and token.
The database is the source of truth. Every state change appends an immutable event, and a task is
claimed with one atomic write (compare-and-set inside a BEGIN IMMEDIATE transaction), so the same
task can never run twice.

Runs on VM 1 (FastAPI + SQLite). All endpoints except /health need the bearer token.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterator, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import m2_schema

ROOT = Path(os.environ.get("ENG_ROOT", "/data/eng"))
DB_PATH = ROOT / "eng.db"
TOKEN = (ROOT / "token").read_text().strip()
DEFAULT_LEASE_S = 60
TERMINAL = ("done", "failed", "cancelled")
_lock = threading.Lock()
_bridge = None  # bridge_client.BridgeClient once startup finds ENG_BRIDGE_URL
_poller = None  # streaming.Poller while the service is running
_poller_task = None
_crew = None  # mission.crew.Crew while the agent team is running (MISSION_ENABLED=1)


# ---------- storage ----------
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    repo TEXT NOT NULL DEFAULT '',
    base_branch TEXT NOT NULL DEFAULT 'main',
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'engineer',
    objective TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'ready'
      CHECK (state IN ('pending','ready','claimed','running','done','failed','cancelled','interrupted')),
    idem_key TEXT,
    claim_token TEXT,
    claimed_by TEXT NOT NULL DEFAULT '',
    claim_expires_at TEXT,
    heartbeat_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    timeout_s INTEGER NOT NULL DEFAULT 1800,
    result TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (session_id, idem_key)
);
CREATE INDEX IF NOT EXISTS tasks_session_state ON tasks(session_id, state);
CREATE TABLE IF NOT EXISTS task_deps (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (task_id, depends_on),
    CHECK (task_id != depends_on)
);
CREATE TABLE IF NOT EXISTS agents (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'spawned'
      CHECK (state IN ('spawned','idle','busy','done','failed','stopped')),
    current_task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    spawned_at TEXT NOT NULL,
    heartbeat_at TEXT,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','approved','denied')),
    payload TEXT NOT NULL DEFAULT '{}',
    requested_at TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, seq)
);
"""


def db() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=30000")
    return c


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    """A write transaction that takes the database write lock up front, so a claim is atomic
    even when another process (a worker) is writing at the same time."""
    with _lock:
        c = db()
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()


@contextmanager
def read() -> Iterator[sqlite3.Connection]:
    c = db()
    try:
        yield c
    finally:
        c.close()


def init_db() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    with _lock:
        c = db()
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
        finally:
            c.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _lease_until(seconds: int) -> str:
    return _iso(datetime.now(timezone.utc) + timedelta(seconds=seconds))


# ---------- secret scrubbing (events are immutable, so scrub before storing) ----------
_SECRET_KEY = re.compile(r"(token|secret|password|passwd|api[_-]?key|authorization|private[_-]?key|credential)", re.I)
_SECRET_VALUE = (
    (re.compile(r"\bibssh_[A-Za-z0-9]+"), "[redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"), "[redacted]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{8,}=*"), "Bearer [redacted]"),
)


def _scrub_value(value: str) -> str:
    for rx, replacement in _SECRET_VALUE:
        value = rx.sub(replacement, value)
    return value


def scrub(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: ("[redacted]" if _SECRET_KEY.search(str(k)) else scrub(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v) for v in obj]
    if isinstance(obj, str):
        return _scrub_value(obj)
    return obj


def add_event(c: sqlite3.Connection, sid: int, etype: str, actor: str = "system", payload: Optional[dict] = None) -> int:
    """Append the next event for this session. Must be called inside tx()."""
    seq = c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE session_id=?", (sid,)).fetchone()[0]
    text = json.dumps(scrub(payload or {}), ensure_ascii=False, default=str)
    if len(text) > 4000:
        text = json.dumps({"truncated": True, "preview": text[:3900]}, ensure_ascii=False)
    c.execute("INSERT INTO events (session_id, seq, type, actor, payload, created_at) VALUES (?,?,?,?,?,?)",
              (sid, seq, etype, actor, text, now_iso()))
    return seq


def _deps(c: sqlite3.Connection, tid: int) -> list[int]:
    return [r[0] for r in c.execute("SELECT depends_on FROM task_deps WHERE task_id=? ORDER BY depends_on", (tid,))]


def _dependents(c: sqlite3.Connection, tid: int) -> list[int]:
    return [r[0] for r in c.execute("SELECT task_id FROM task_deps WHERE depends_on=? ORDER BY task_id", (tid,))]


def _all_deps_done(c: sqlite3.Connection, tid: int) -> bool:
    blocked = c.execute(
        "SELECT 1 FROM task_deps d JOIN tasks t ON t.id=d.depends_on "
        "WHERE d.task_id=? AND t.state!='done' LIMIT 1", (tid,)).fetchone()
    return blocked is None


def task_out(r: sqlite3.Row, c: sqlite3.Connection, with_token: bool = False) -> dict:
    out = dict(r)
    out["result"] = json.loads(r["result"]) if r["result"] else None
    out["depends_on"] = _deps(c, r["id"])
    out["dependents"] = _dependents(c, r["id"])
    if not with_token:
        out.pop("claim_token", None)
    return out


def event_out(r: sqlite3.Row) -> dict:
    out = dict(r)
    out["payload"] = json.loads(r["payload"])
    return out


def get_session_row(c: sqlite3.Connection, sid: int) -> sqlite3.Row:
    r = c.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
    if not r:
        raise HTTPException(404, f"session {sid} not found")
    return r


def get_task_row(c: sqlite3.Connection, tid: int) -> sqlite3.Row:
    r = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not r:
        raise HTTPException(404, f"task {tid} not found")
    return r


def _cancel_dependents(c: sqlite3.Connection, root: int, reason: str) -> None:
    """Cancel every non-terminal task downstream of `root`, transitively.
    Terminal downstream tasks (already done/failed/cancelled/interrupted) are left alone."""
    seen = {root}
    stack = _dependents(c, root)
    while stack:
        tid = stack.pop()
        if tid in seen:
            continue
        seen.add(tid)
        r = c.execute("SELECT state, session_id FROM tasks WHERE id=?", (tid,)).fetchone()
        if not r or r["state"] == "done":
            continue
        if r["state"] not in TERMINAL and r["state"] != "interrupted":
            c.execute("UPDATE tasks SET state='cancelled', error=?, claim_token=NULL, claim_expires_at=NULL,"
                      " finished_at=?, updated_at=? WHERE id=?",
                      (reason, now_iso(), now_iso(), tid))
            add_event(c, r["session_id"], "task.cancelled", "system",
                      {"task_id": tid, "reason": reason, "caused_by": root})
        stack.extend(_dependents(c, tid))


def _unblock_dependents(c: sqlite3.Connection, done_id: int) -> None:
    for child in _dependents(c, done_id):
        r = c.execute("SELECT state, session_id FROM tasks WHERE id=?", (child,)).fetchone()
        if r and r["state"] == "pending" and _all_deps_done(c, child):
            c.execute("UPDATE tasks SET state='ready', updated_at=? WHERE id=?", (now_iso(), child))
            add_event(c, r["session_id"], "task.ready", "system", {"task_id": child, "unblocked_by": done_id})


def _fail_task(c: sqlite3.Connection, r: sqlite3.Row, error: str, actor: str = "system") -> None:
    c.execute("UPDATE tasks SET state='failed', error=?, claim_token=NULL, claim_expires_at=NULL,"
              " finished_at=?, updated_at=? WHERE id=?", (error, now_iso(), now_iso(), r["id"]))
    add_event(c, r["session_id"], "task.failed", actor, {"task_id": r["id"], "error": error})
    _cancel_dependents(c, r["id"], f"upstream task {r['id']} failed")


def _requeue_expired(c: sqlite3.Connection, sid: Optional[int] = None) -> None:
    sql = "SELECT * FROM tasks WHERE state IN ('claimed','running') AND claim_expires_at IS NOT NULL AND claim_expires_at < ?"
    args: list = [now_iso()]
    if sid is not None:
        sql += " AND session_id=?"; args.append(sid)
    for r in c.execute(sql, args).fetchall():
        if r["attempts"] >= r["max_attempts"]:
            _fail_task(c, r, "claim lease expired and attempts are exhausted")
        else:
            c.execute("UPDATE tasks SET state='ready', claim_token=NULL, claimed_by='', claim_expires_at=NULL,"
                      " updated_at=? WHERE id=?", (now_iso(), r["id"]))
            add_event(c, r["session_id"], "task.requeued", "system",
                      {"task_id": r["id"], "attempts": r["attempts"]})


def _interrupt_rows(c: sqlite3.Connection) -> int:
    interrupted = 0
    cols = {row[1] for row in c.execute("PRAGMA table_info(tasks)")}
    has_review = "review_state" in cols
    has_exec = "execution_id" in cols and c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='executions'").fetchone() is not None
    rows = c.execute("SELECT * FROM tasks WHERE state IN ('claimed','running')").fetchall()
    for r in rows:
        if has_review and r["review_state"] == "pending":
            continue  # executed and awaiting review: there is no worker and nothing to interrupt
        if has_exec and r["execution_id"] is not None:
            ex = c.execute("SELECT state FROM executions WHERE id=?", (r["execution_id"],)).fetchone()
            if ex is not None and ex["state"] in ("queued", "running"):
                continue  # reconciliation or the poller owns this execution
        c.execute("UPDATE tasks SET state='interrupted', error=?, claim_token=NULL, claim_expires_at=NULL,"
                  " finished_at=?, updated_at=? WHERE id=?",
                  ("service restarted while the task was in flight", now_iso(), now_iso(), r["id"]))
        add_event(c, r["session_id"], "task.interrupted", "system",
                  {"task_id": r["id"], "from": r["state"]})
        interrupted += 1
    c.execute("UPDATE agents SET state='stopped', finished_at=? WHERE state IN ('spawned','idle','busy')",
              (now_iso(),))
    return interrupted


def interrupt_inflight(c: Optional[sqlite3.Connection] = None) -> int:
    """After a restart, claim-based tasks that were in flight are marked interrupted and never re-run.
    Review-pending tasks and tasks owned by a queued/running execution are left for reconciliation.
    Pass a connection only when the caller already owns the transaction."""
    if c is not None:
        return _interrupt_rows(c)
    with tx() as conn:
        return _interrupt_rows(conn)


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def startup_sequence(bridge=None):
    """Bring the service up in the only safe order: apply the M2 schema, ask the bridge about
    every in-flight execution (reconcile never submits), then interrupt whatever is left, and
    finally return a poller for confirmed-in-flight work. A bridge we cannot build or reach
    leaves every execution untouched — never a guessed success, never an automatic re-run."""
    global _bridge, _poller
    import bridge_client
    import executions
    import streaming
    from mission import ops as mission_ops, schema as mission_schema, store as mission_store

    init_db()
    with tx() as c:
        m2_schema.ensure_m2_schema(c)
        mission_schema.ensure(c)
        mission_ops.seed(c)
        mission_store.recover_on_start(c)

    if bridge is None and bridge_client.configured():
        try:
            bridge = bridge_client.client_from_env()
        except bridge_client.BridgeError:
            bridge = None
    _bridge = bridge
    if bridge is not None:
        try:
            # no transaction is open while the bridge answers, and the pass ends at the first outage
            executions.reconcile_startup_live(
                bridge, read, tx, budget_s=_env_seconds("ENG_RECONCILE_BUDGET_S", executions.RECONCILE_BUDGET_S))
        except bridge_client.BridgeError:
            pass  # misbehaving bridge: what was applied stays, and nothing gets re-run

    interrupt_inflight()

    _poller = streaming.Poller(
        bridge,
        interval=_env_seconds("ENG_POLL_INTERVAL_S", streaming.DEFAULT_INTERVAL),
        diff_interval=_env_seconds("ENG_DIFF_INTERVAL_S", 5.0),
    ) if bridge is not None else None
    return _poller


# ---------- API ----------
def auth(authorization: str = Header(default="")) -> None:
    got = authorization.removeprefix("Bearer ").strip()
    if not got or not hmac.compare_digest(got.encode(), TOKEN.encode()):
        raise HTTPException(401, "invalid or missing bearer token")


app = FastAPI(title="ATLAS engineering orchestrator", version="1.0")
A = [Depends(auth)]


@app.on_event("startup")
async def _startup() -> None:
    global _poller_task, _crew
    from mission import config as mission_config, crew as mission_crew
    poller = startup_sequence()
    if mission_config.enabled():
        _crew = mission_crew.Crew.from_env(sys.modules[__name__])
        _crew.start()
    if poller is not None:
        _poller_task = asyncio.create_task(poller.run_forever())


@app.on_event("shutdown")
async def _shutdown() -> None:
    global _poller, _poller_task, _bridge, _crew
    if _crew is not None:
        _crew.stop()
        _crew = None
    if _poller is not None:
        _poller.stop()
    if _poller_task is not None:
        _poller_task.cancel()
        with suppress(asyncio.CancelledError):
            await _poller_task
        _poller_task = None
    if _bridge is not None:
        _bridge.close()
        _bridge = None
    _poller = None


@app.get("/health")
def health() -> dict:
    with read() as c:
        sessions = c.execute("SELECT COUNT(*) FROM sessions WHERE state='open'").fetchone()[0]
        active = c.execute("SELECT COUNT(*) FROM tasks WHERE state IN ('claimed','running')").fetchone()[0]
        ready = c.execute("SELECT COUNT(*) FROM tasks WHERE state='ready'").fetchone()[0]
    return {"ok": True, "service": "atlas-eng", "sessions_open": sessions, "tasks_active": active,
            "tasks_ready": ready}


class SessionIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    repo: str = Field(default="", max_length=500)
    base_branch: str = Field(default="main", max_length=120)


@app.post("/sessions", status_code=201, dependencies=A)
def create_session(body: SessionIn) -> dict:
    ts = now_iso()
    with tx() as c:
        sid = c.execute("INSERT INTO sessions (title, repo, base_branch, created_at, updated_at) VALUES (?,?,?,?,?)",
                        (scrub(body.title.strip()), scrub(body.repo.strip()),
                         scrub(body.base_branch.strip() or "main"), ts, ts)).lastrowid
        add_event(c, sid, "session.created", "orchestrator",
                  {"title": body.title.strip(), "repo": body.repo.strip(), "base_branch": body.base_branch.strip()})
        return dict(c.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())


@app.get("/sessions", dependencies=A)
def list_sessions(state: Literal["open", "cancelled", "all"] = "open",
                  limit: int = Query(50, ge=1, le=200)) -> dict:
    sql, args = "SELECT * FROM sessions", []
    if state != "all":
        sql += " WHERE state=?"; args.append(state)
    sql += " ORDER BY id DESC LIMIT ?"; args.append(limit)
    with read() as c:
        rows = [dict(r) for r in c.execute(sql, args)]
    return {"count": len(rows), "sessions": rows}


@app.get("/sessions/{sid}", dependencies=A)
def get_session(sid: int) -> dict:
    with read() as c:
        s = get_session_row(c, sid)
        counts = {r[0]: r[1] for r in c.execute(
            "SELECT state, COUNT(*) FROM tasks WHERE session_id=? GROUP BY state", (sid,))}
        agents = c.execute("SELECT COUNT(*) FROM agents WHERE session_id=? AND state NOT IN ('done','failed','stopped')",
                           (sid,)).fetchone()[0]
        last = c.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE session_id=?", (sid,)).fetchone()[0]
    return {**dict(s), "task_counts": counts, "open_tasks": sum(
        n for st, n in counts.items() if st not in TERMINAL and st != "interrupted"),
        "live_agents": agents, "last_seq": last}


@app.post("/sessions/{sid}/cancel", dependencies=A)
def cancel_session(sid: int) -> dict:
    with tx() as c:
        s = get_session_row(c, sid)
        if s["state"] == "cancelled":
            return dict(c.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
        ts = now_iso()
        rows = c.execute("SELECT id, state FROM tasks WHERE session_id=? AND state NOT IN ('done','failed','cancelled')",
                         (sid,)).fetchall()
        for r in rows:
            c.execute("UPDATE tasks SET state='cancelled', error='session cancelled', claim_token=NULL,"
                      " claim_expires_at=NULL, finished_at=?, updated_at=? WHERE id=?", (ts, ts, r["id"]))
            add_event(c, sid, "task.cancelled", "orchestrator",
                      {"task_id": r["id"], "reason": "session cancelled", "from": r["state"]})
        c.execute("UPDATE agents SET state='stopped', finished_at=? WHERE session_id=? AND state NOT IN ('done','failed','stopped')",
                  (ts, sid))
        c.execute("UPDATE sessions SET state='cancelled', updated_at=? WHERE id=?", (ts, sid))
        add_event(c, sid, "session.cancelled", "orchestrator", {"cancelled_tasks": len(rows)})
        return dict(c.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())


class TaskIn(BaseModel):
    objective: str = Field(min_length=1, max_length=4000)
    role: str = Field(default="engineer", max_length=60)
    depends_on: list[int] = Field(default_factory=list)
    idem_key: Optional[str] = Field(default=None, max_length=200)
    max_attempts: int = Field(default=3, ge=1, le=20)
    timeout_s: int = Field(default=1800, ge=10, le=86400)


class ClaimIn(BaseModel):
    role: Optional[str] = Field(default=None, max_length=60)
    agent: str = Field(default="", max_length=100)
    lease_s: int = Field(default=DEFAULT_LEASE_S, ge=5, le=3600)


class HeartbeatIn(BaseModel):
    token: str = Field(min_length=8, max_length=200)
    lease_s: int = Field(default=DEFAULT_LEASE_S, ge=5, le=3600)


@app.post("/sessions/{sid}/tasks", status_code=201, dependencies=A)
def create_task(sid: int, body: TaskIn, response: Response) -> dict:
    deps = sorted(set(body.depends_on))
    idem = (body.idem_key or "").strip() or None
    with tx() as c:
        s = get_session_row(c, sid)
        if s["state"] == "cancelled":
            raise HTTPException(409, "session is cancelled")
        if idem:
            existing = c.execute("SELECT * FROM tasks WHERE session_id=? AND idem_key=?",
                                 (sid, idem)).fetchone()
            if existing:
                response.status_code = 200
                return {"task": task_out(existing, c), "duplicate": True}
        for dep in deps:
            d = get_task_row(c, dep)
            if d["session_id"] != sid:
                raise HTTPException(422, f"task {dep} belongs to session {d['session_id']}, not {sid}")
        state = "ready" if not deps or all(
            c.execute("SELECT state FROM tasks WHERE id=?", (d,)).fetchone()[0] == "done" for d in deps) else "pending"
        ts = now_iso()
        tid = c.execute(
            "INSERT INTO tasks (session_id, role, objective, state, idem_key, max_attempts, timeout_s, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, body.role.strip() or "engineer", scrub(body.objective.strip()), state, idem,
             body.max_attempts, body.timeout_s, ts, ts)).lastrowid
        for dep in deps:
            c.execute("INSERT INTO task_deps (task_id, depends_on, created_at) VALUES (?,?,?)", (tid, dep, ts))
        add_event(c, sid, "task.created", "orchestrator",
                  {"task_id": tid, "role": body.role.strip(), "objective": body.objective.strip()[:300],
                   "depends_on": deps, "state": state})
        r = get_task_row(c, tid)
        return {"task": task_out(r, c), "duplicate": False}


@app.get("/sessions/{sid}/tasks", dependencies=A)
def list_tasks(sid: int, state: Optional[str] = None, role: Optional[str] = None,
               limit: int = Query(100, ge=1, le=500)) -> dict:
    sql, args = "SELECT * FROM tasks WHERE session_id=?", [sid]
    if state and state != "all":
        sql += " AND state=?"; args.append(state)
    if role:
        sql += " AND role=?"; args.append(role)
    sql += " ORDER BY id LIMIT ?"; args.append(limit)
    with read() as c:
        get_session_row(c, sid)
        rows = c.execute(sql, args).fetchall()
        tasks = [task_out(r, c) for r in rows]
    return {"count": len(tasks), "tasks": tasks}


@app.get("/tasks/{tid}", dependencies=A)
def get_task(tid: int) -> dict:
    with read() as c:
        return task_out(get_task_row(c, tid), c)


@app.post("/sessions/{sid}/tasks/claim", dependencies=A)
def claim_task(sid: int, body: Optional[ClaimIn] = None) -> dict:
    body = body or ClaimIn()
    with tx() as c:
        s = get_session_row(c, sid)
        if s["state"] == "cancelled":
            raise HTTPException(409, "session is cancelled")
        _requeue_expired(c, sid)
        sql, args = "SELECT * FROM tasks WHERE session_id=? AND state='ready'", [sid]
        if body.role:
            sql += " AND role=?"; args.append(body.role)
        sql += " ORDER BY id LIMIT 1"
        r = c.execute(sql, args).fetchone()
        if not r:
            return {"task": None}
        token = secrets.token_urlsafe(24)
        n = c.execute(
            "UPDATE tasks SET state='claimed', claim_token=?, claimed_by=?, claim_expires_at=?,"
            " attempts=attempts+1, updated_at=? WHERE id=? AND state='ready'",
            (token, body.agent.strip(), _lease_until(body.lease_s), now_iso(), r["id"])).rowcount
        if n != 1:  # cannot happen inside BEGIN IMMEDIATE, but never hand out a task twice
            return {"task": None}
        add_event(c, sid, "task.claimed", body.agent.strip() or "agent",
                  {"task_id": r["id"], "lease_s": body.lease_s, "attempt": r["attempts"] + 1})
        return {"task": task_out(get_task_row(c, r["id"]), c, with_token=True)}


def _check_claim(c: sqlite3.Connection, tid: int, token: str) -> sqlite3.Row:
    r = get_task_row(c, tid)
    if r["state"] not in ("claimed", "running"):
        raise HTTPException(409, f"task {tid} is {r['state']}, not in flight")
    if not r["claim_token"] or not hmac.compare_digest(r["claim_token"], token):
        raise HTTPException(409, "claim token does not match (the lease may have moved to another worker)")
    return r


@app.post("/tasks/{tid}/heartbeat", dependencies=A)
def heartbeat(tid: int, body: HeartbeatIn) -> dict:
    with tx() as c:
        r = _check_claim(c, tid, body.token)
        new_state = "running" if r["state"] == "claimed" else r["state"]
        ts = now_iso()
        c.execute("UPDATE tasks SET state=?, heartbeat_at=?, claim_expires_at=?, updated_at=? WHERE id=?",
                  (new_state, ts, _lease_until(body.lease_s), ts, tid))
        if new_state != r["state"]:
            add_event(c, r["session_id"], "task.running", r["claimed_by"] or "agent", {"task_id": tid})
        return task_out(get_task_row(c, tid), c)


class CompleteIn(BaseModel):
    token: str = Field(min_length=8, max_length=200)
    result: Any = None


class FailIn(BaseModel):
    token: str = Field(min_length=8, max_length=200)
    error: str = Field(min_length=1, max_length=4000)


@app.post("/tasks/{tid}/complete", dependencies=A)
def complete_task(tid: int, body: CompleteIn) -> dict:
    with tx() as c:
        r = _check_claim(c, tid, body.token)
        result = json.dumps(scrub(body.result), ensure_ascii=False, default=str) if body.result is not None else None
        ts = now_iso()
        c.execute("UPDATE tasks SET state='done', result=?, claim_token=NULL, claim_expires_at=NULL,"
                  " finished_at=?, updated_at=? WHERE id=?", (result, ts, ts, tid))
        add_event(c, r["session_id"], "task.done", r["claimed_by"] or "agent",
                  {"task_id": tid, "result": body.result})
        _unblock_dependents(c, tid)
        return task_out(get_task_row(c, tid), c)


@app.post("/tasks/{tid}/fail", dependencies=A)
def fail_task(tid: int, body: FailIn) -> dict:
    with tx() as c:
        r = _check_claim(c, tid, body.token)
        _fail_task(c, r, scrub(body.error), r["claimed_by"] or "agent")
        return task_out(get_task_row(c, tid), c)


class CancelTaskIn(BaseModel):
    reason: str = Field(default="cancelled by orchestrator", max_length=500)


@app.post("/tasks/{tid}/cancel", dependencies=A)
def cancel_task(tid: int, body: Optional[CancelTaskIn] = None) -> dict:
    body = body or CancelTaskIn()
    with tx() as c:
        r = get_task_row(c, tid)
        if r["state"] == "cancelled":
            return task_out(r, c)
        if r["state"] in TERMINAL or r["state"] == "interrupted":
            raise HTTPException(409, f"task {tid} is {r['state']} and cannot be cancelled")
        ts = now_iso()
        c.execute("UPDATE tasks SET state='cancelled', error=?, claim_token=NULL, claim_expires_at=NULL,"
                  " finished_at=?, updated_at=? WHERE id=?", (scrub(body.reason), ts, ts, tid))
        add_event(c, r["session_id"], "task.cancelled", "orchestrator",
                  {"task_id": tid, "reason": body.reason, "from": r["state"]})
        _cancel_dependents(c, tid, f"upstream task {tid} was cancelled")
        return task_out(get_task_row(c, tid), c)


class DepsIn(BaseModel):
    depends_on: list[int] = Field(min_length=1)


def _would_cycle(c: sqlite3.Connection, task_id: int, depends_on: int) -> bool:
    """True if `task_id` is reachable from `depends_on` through dependency edges."""
    seen, stack = set(), [depends_on]
    while stack:
        x = stack.pop()
        if x == task_id:
            return True
        if x in seen:
            continue
        seen.add(x)
        stack.extend(_deps(c, x))
    return False


@app.post("/tasks/{tid}/deps", dependencies=A)
def add_deps(tid: int, body: DepsIn) -> dict:
    with tx() as c:
        t = get_task_row(c, tid)
        if t["state"] not in ("pending", "ready"):
            raise HTTPException(409, f"dependencies cannot change while the task is {t['state']}")
        added = []
        for dep in sorted(set(body.depends_on)):
            if dep == tid:
                raise HTTPException(422, "a task cannot depend on itself")
            d = get_task_row(c, dep)
            if d["session_id"] != t["session_id"]:
                raise HTTPException(422, f"task {dep} belongs to a different session")
            if dep in _deps(c, tid):
                continue
            if _would_cycle(c, tid, dep):
                raise HTTPException(409, f"adding {tid} -> depends on {dep} would create a cycle")
            c.execute("INSERT INTO task_deps (task_id, depends_on, created_at) VALUES (?,?,?)", (tid, dep, now_iso()))
            add_event(c, t["session_id"], "task.dep_added", "orchestrator", {"task_id": tid, "depends_on": dep})
            added.append(dep)
        if added:
            ts = now_iso()
            if t["state"] == "ready" and not _all_deps_done(c, tid):
                c.execute("UPDATE tasks SET state='pending', updated_at=? WHERE id=?", (ts, tid))
            elif t["state"] == "pending" and _all_deps_done(c, tid):
                c.execute("UPDATE tasks SET state='ready', updated_at=? WHERE id=?", (ts, tid))
                add_event(c, t["session_id"], "task.ready", "system", {"task_id": tid, "unblocked_by": "all deps done"})
        return task_out(get_task_row(c, tid), c)


class AgentIn(BaseModel):
    role: str = Field(min_length=1, max_length=60)
    label: str = Field(default="", max_length=100)


class AgentPatch(BaseModel):
    state: Optional[Literal["spawned", "idle", "busy", "done", "failed", "stopped"]] = None
    current_task_id: Optional[int] = None


@app.post("/sessions/{sid}/agents", status_code=201, dependencies=A)
def spawn_agent(sid: int, body: AgentIn) -> dict:
    with tx() as c:
        s = get_session_row(c, sid)
        if s["state"] == "cancelled":
            raise HTTPException(409, "session is cancelled")
        ts = now_iso()
        aid = c.execute("INSERT INTO agents (session_id, role, label, spawned_at, heartbeat_at) VALUES (?,?,?,?,?)",
                        (sid, body.role.strip(), body.label.strip(), ts, ts)).lastrowid
        add_event(c, sid, "agent.spawned", "orchestrator",
                  {"agent_id": aid, "role": body.role.strip(), "label": body.label.strip()})
        return dict(c.execute("SELECT * FROM agents WHERE id=?", (aid,)).fetchone())


@app.get("/sessions/{sid}/agents", dependencies=A)
def list_agents(sid: int) -> dict:
    with read() as c:
        get_session_row(c, sid)
        rows = [dict(r) for r in c.execute("SELECT * FROM agents WHERE session_id=? ORDER BY id", (sid,))]
    return {"count": len(rows), "agents": rows}


@app.post("/agents/{aid}/heartbeat", dependencies=A)
def agent_heartbeat(aid: int) -> dict:
    with tx() as c:
        r = c.execute("SELECT * FROM agents WHERE id=?", (aid,)).fetchone()
        if not r:
            raise HTTPException(404, f"agent {aid} not found")
        c.execute("UPDATE agents SET heartbeat_at=? WHERE id=?", (now_iso(), aid))
        return dict(c.execute("SELECT * FROM agents WHERE id=?", (aid,)).fetchone())


@app.patch("/agents/{aid}", dependencies=A)
def update_agent(aid: int, body: AgentPatch) -> dict:
    with tx() as c:
        r = c.execute("SELECT * FROM agents WHERE id=?", (aid,)).fetchone()
        if not r:
            raise HTTPException(404, f"agent {aid} not found")
        sets, args = [], []
        if body.state is not None:
            sets.append("state=?"); args.append(body.state)
            if body.state in ("done", "failed", "stopped"):
                sets.append("finished_at=?"); args.append(now_iso())
        if body.current_task_id is not None:
            t = get_task_row(c, body.current_task_id)
            if t["session_id"] != r["session_id"]:
                raise HTTPException(422, "task belongs to a different session")
            sets.append("current_task_id=?"); args.append(body.current_task_id)
        if not sets:
            raise HTTPException(400, "nothing to change")
        sets.append("heartbeat_at=?"); args.append(now_iso())
        c.execute(f"UPDATE agents SET {', '.join(sets)} WHERE id=?", (*args, aid))
        add_event(c, r["session_id"], "agent.updated", "orchestrator",
                  {"agent_id": aid, "state": body.state, "current_task_id": body.current_task_id})
        return dict(c.execute("SELECT * FROM agents WHERE id=?", (aid,)).fetchone())


class ApprovalIn(BaseModel):
    kind: str = Field(min_length=1, max_length=100)
    task_id: Optional[int] = None
    payload: Any = None


class DecisionIn(BaseModel):
    approved: bool
    by: str = Field(min_length=1, max_length=100)


@app.post("/sessions/{sid}/approvals", status_code=201, dependencies=A)
def request_approval(sid: int, body: ApprovalIn) -> dict:
    with tx() as c:
        get_session_row(c, sid)
        if body.task_id is not None:
            t = get_task_row(c, body.task_id)
            if t["session_id"] != sid:
                raise HTTPException(422, "task belongs to a different session")
        aid = c.execute("INSERT INTO approvals (session_id, task_id, kind, payload, requested_at) VALUES (?,?,?,?,?)",
                        (sid, body.task_id, body.kind.strip(),
                         json.dumps(scrub(body.payload), ensure_ascii=False, default=str), now_iso())).lastrowid
        add_event(c, sid, "approval.requested", "orchestrator",
                  {"approval_id": aid, "kind": body.kind.strip(), "task_id": body.task_id})
        return dict(c.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone())


@app.get("/sessions/{sid}/approvals", dependencies=A)
def list_approvals(sid: int, state: Literal["pending", "approved", "denied", "all"] = "all") -> dict:
    sql, args = "SELECT * FROM approvals WHERE session_id=?", [sid]
    if state != "all":
        sql += " AND state=?"; args.append(state)
    sql += " ORDER BY id"
    with read() as c:
        get_session_row(c, sid)
        rows = [dict(r) for r in c.execute(sql, args)]
    return {"count": len(rows), "approvals": rows}


@app.post("/approvals/{aid}/decide", dependencies=A)
def decide_approval(aid: int, body: DecisionIn) -> dict:
    with tx() as c:
        r = c.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
        if not r:
            raise HTTPException(404, f"approval {aid} not found")
        if r["state"] != "pending":
            raise HTTPException(409, f"approval {aid} is already {r['state']}")
        if c.execute("SELECT 1 FROM sqlite_master WHERE name='mc_goals'").fetchone() and c.execute(
                "SELECT 1 FROM mc_goals WHERE session_id=?", (r["session_id"],)).fetchone():
            raise HTTPException(409, f"mission approvals are decided at /mission/approvals/{aid}")
        state = "approved" if body.approved else "denied"
        c.execute("UPDATE approvals SET state=?, decided_by=?, decided_at=? WHERE id=?",
                  (state, body.by.strip(), now_iso(), aid))
        add_event(c, r["session_id"], "approval.decided", body.by.strip(),
                  {"approval_id": aid, "state": state, "task_id": r["task_id"]})
        return dict(c.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone())


@app.get("/sessions/{sid}/events", dependencies=A)
def list_events(sid: int, after: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=2000)) -> dict:
    with read() as c:
        get_session_row(c, sid)
        rows = c.execute("SELECT * FROM events WHERE session_id=? AND seq>? ORDER BY seq LIMIT ?",
                         (sid, after, limit)).fetchall()
    events = [event_out(r) for r in rows]
    return {"count": len(events), "events": events, "last_seq": events[-1]["seq"] if events else after}


def fetch_events(sid: int, after: int, limit: int = 200) -> list[sqlite3.Row]:
    with read() as c:
        return c.execute("SELECT * FROM events WHERE session_id=? AND seq>? ORDER BY seq LIMIT ?",
                         (sid, after, limit)).fetchall()


async def event_lines(sid: int, after: int = 0, poll: float = 0.5,
                      max_seconds: Optional[float] = None) -> AsyncIterator[str]:
    """Replay events after `after`, then stream new ones. Each line chunk is one SSE record;
    the stream is resumable because every record carries its sequence number as the SSE id."""
    started = last_ping = time.monotonic()
    while max_seconds is None or time.monotonic() - started < max_seconds:
        for r in fetch_events(sid, after):
            after = r["seq"]
            yield f"id: {r['seq']}\nevent: {r['type']}\ndata: {r['payload']}\n\n"
        if time.monotonic() - last_ping >= 15:
            last_ping = time.monotonic()
            yield ": keepalive\n\n"
        await asyncio.sleep(poll)


@app.get("/sessions/{sid}/events/stream", dependencies=A)
async def stream_events(sid: int, after: int = Query(0, ge=0), last_event_id: Optional[str] = Header(default=None)):
    if last_event_id and last_event_id.isdigit():
        after = int(last_event_id)
    with read() as c:
        get_session_row(c, sid)
    return StreamingResponse(event_lines(sid, after), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                      "Connection": "keep-alive"})


from m2_routes import router as _m2_router

app.include_router(_m2_router)

from mission.routes import router as _mission_router

app.include_router(_mission_router)
