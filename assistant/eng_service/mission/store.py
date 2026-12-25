"""Durable state for goals and tasks, on top of the M1 tables. Every function takes an open transaction."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import ValidationError

from . import config, contracts
from .team import AGENT_FOR_KIND, TEAM

PRIORITY = {"low": 0, "medium": 1, "high": 2, "urgent": 3}
ACTIVE_GOAL = ("queued", "running", "awaiting_approval")
BLOCKING = ("build_plan", "build_result", "content", "report", "pa_actions")   # approvals a goal waits for
LEASE_S = 240
OUTAGE_LIMIT_S = 24 * 3600
# Runaway protection, not a target: a normal goal uses a third to a half of this. Full web pages need far more than abstracts.
TOKEN_BUDGET = {"quick": 120_000, "standard": 300_000, "deep": 600_000}
_known_secrets: set[str] = set()


def _app():
    import app
    return app


def know_secret(value: str) -> None:
    if len(value) >= 12:
        _known_secrets.add(value)


def clean(text: str) -> str:
    """Remove anything that looks like, or is known to be, a secret."""
    text = _app()._scrub_value(text)
    for s in _known_secrets:
        text = text.replace(s, "[redacted]")
    return text


def clean_json(obj: Any) -> str:
    return clean(json.dumps(obj, ensure_ascii=False, default=str))


def event(c, sid: int, etype: str, actor: str, **payload) -> None:
    _app().add_event(c, sid, etype, actor, json.loads(clean_json(payload)))


# ---------- goals ----------
def goal_row(c, sid: int) -> sqlite3.Row:
    r = c.execute("SELECT * FROM mc_goals WHERE session_id=?", (sid,)).fetchone()
    if r is None:
        raise _app().HTTPException(404, f"goal {sid} not found")
    return r


def idem(kind: str, text: str, ref: str = "") -> str:
    text = " ".join(re.findall(r"[^\W_]+", text.lower()))
    return hashlib.sha256(f"{kind}|{ref}|{text}".encode()).hexdigest()


def create_goal(c, text: str, *, kind: str = "auto", source: str = "dashboard", source_ref: str = "",
                priority: str = "medium", project: str = "", depth: str = "standard") -> tuple[sqlite3.Row, bool]:
    """(goal, duplicate). The same request while one is active, or finished within ten minutes, is the same goal."""
    app = _app()
    text = clean(text.strip())
    key = idem(kind, text, source_ref if source == "schedule" else "")
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(timespec="seconds")
    dup = c.execute(f"SELECT * FROM mc_goals WHERE idem_key=? AND (state IN ({','.join('?' * len(ACTIVE_GOAL))})"
                    " OR (created_at>=? AND state='done')) ORDER BY session_id DESC LIMIT 1",
                    (key, *ACTIVE_GOAL, recent)).fetchone()
    if dup:
        return dup, True
    ts, title = app.now_iso(), " ".join(text.split())[:110]
    sid = c.execute("INSERT INTO sessions (title, repo, base_branch, created_at, updated_at) VALUES (?,?,?,?,?)",
                    (title, "", config.env("MISSION_BASE_BRANCH", "main"), ts, ts)).lastrowid
    c.execute("INSERT INTO mc_goals (session_id, kind, goal, title, source, source_ref, idem_key, priority, project, depth,"
              " token_budget, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (sid, kind, text, title, source, source_ref, key, priority, project, depth, TOKEN_BUDGET[depth], ts, ts))
    event(c, sid, "goal.created", source, title=title, kind=kind, priority=priority)
    add_task(c, sid, "intake", "Understand and break down the goal", contracts.Brief(
        objective=text, expected_output="Goal kind, title, and a breakdown into distinct pieces",
        budget=contracts.Budget(tool_calls=0, seconds=240, sources=0),
        stop_when=["the breakdown covers the goal"]), idem_key="intake")
    return goal_row(c, sid), False


def add_task(c, sid: int, kind: str, title: str, brief: contracts.Brief, *, deps: list[int] = (), soft: bool = False,
             idem_key: str | None = None, max_attempts: int = 3) -> int:
    app = _app()
    if idem_key:
        old = c.execute("SELECT id FROM tasks WHERE session_id=? AND idem_key=?", (sid, idem_key)).fetchone()
        if old:
            return old[0]
    agent, ts = AGENT_FOR_KIND[kind], app.now_iso()
    pri = PRIORITY[goal_row(c, sid)["priority"]]
    tid = c.execute("INSERT INTO tasks (session_id, role, objective, state, idem_key, max_attempts, timeout_s, created_at,"
                    " updated_at) VALUES (?,?,?,'pending',?,?,?,?,?)",
                    (sid, agent, clean(brief.objective), idem_key, max_attempts, brief.budget.seconds, ts, ts)).lastrowid
    c.execute("INSERT INTO mc_tasks (task_id, session_id, kind, agent, title, priority, brief, soft_fail)"
              " VALUES (?,?,?,?,?,?,?,?)", (tid, sid, kind, agent, clean(title)[:160], pri,
                                            clean(brief.model_dump_json()), int(soft)))
    for d in deps:
        c.execute("INSERT INTO task_deps (task_id, depends_on, created_at) VALUES (?,?,?)", (tid, d, ts))
    event(c, sid, "task.created", "atlas", task_id=tid, agent=agent, title=title, depends_on=list(deps))
    refresh(c, sid)
    return tid


def task_row(c, tid: int) -> sqlite3.Row:
    r = c.execute("SELECT t.*, m.kind, m.agent, m.title, m.priority, m.brief, m.soft_fail, m.not_before, m.outage_since,"
                  " m.note FROM tasks t JOIN mc_tasks m ON m.task_id=t.id WHERE t.id=?", (tid,)).fetchone()
    if r is None:
        raise _app().HTTPException(404, f"mission task {tid} not found")
    return r


def refresh(c, sid: int) -> None:
    """Unblock or cancel waiting tasks, then work out the goal's state. Safe to call after any change."""
    app = _app()
    changed = True
    while changed:
        changed = False
        for t in c.execute("SELECT id FROM tasks WHERE session_id=? AND state='pending'", (sid,)).fetchall():
            deps = c.execute("SELECT t.id, t.state, COALESCE(m.soft_fail,0) soft FROM task_deps d JOIN tasks t"
                             " ON t.id=d.depends_on LEFT JOIN mc_tasks m ON m.task_id=t.id WHERE d.task_id=?",
                             (t["id"],)).fetchall()
            ok = lambda d: d["state"] == "done" or (d["state"] == "failed" and d["soft"])  # noqa: E731
            dead = [d["id"] for d in deps if d["state"] in ("failed", "cancelled") and not ok(d)]
            if dead:
                c.execute("UPDATE tasks SET state='cancelled', error=?, finished_at=?, updated_at=? WHERE id=?",
                          (f"task {dead[0]} did not finish", app.now_iso(), app.now_iso(), t["id"]))
                event(c, sid, "task.cancelled", "system", task_id=t["id"], caused_by=dead[0])
                changed = True
            elif all(ok(d) for d in deps):
                c.execute("UPDATE tasks SET state='ready', updated_at=? WHERE id=?", (app.now_iso(), t["id"]))
                event(c, sid, "task.ready", "system", task_id=t["id"])
    g = goal_row(c, sid)
    if g["state"] not in ACTIVE_GOAL:
        return
    rows = c.execute("SELECT t.state, t.error, t.review_state, m.kind, COALESCE(m.soft_fail,0) soft, m.title FROM tasks t"
                     " JOIN mc_tasks m ON m.task_id=t.id WHERE t.session_id=?", (sid,)).fetchall()
    working = [r for r in rows if r["state"] in ("pending", "ready", "claimed", "running") and r["review_state"] != "pending"]
    waiting = c.execute(f"SELECT 1 FROM approvals WHERE session_id=? AND state='pending' AND kind IN"
                        f" ({','.join('?' * len(BLOCKING))}) LIMIT 1", (sid, *BLOCKING)).fetchone()
    if working:
        started = any(r["state"] not in ("pending", "ready") for r in rows)
        set_goal(c, sid, "running" if started else g["state"] if g["state"] == "running" else "queued")
    elif waiting:
        set_goal(c, sid, "awaiting_approval")
    elif any(r["review_state"] == "pending" for r in rows) and not any(r["kind"] == "review_build" and r["state"] == "failed" for r in rows):
        set_goal(c, sid, "running")               # a DSH result whose review has not been created yet
    else:
        bad = next((r for r in rows if r["state"] in ("failed", "interrupted") and not r["soft"]), None)
        why = f"{bad['title']}: {bad['error']}" if bad else "the workflow ended without a result"
        set_goal(c, sid, "failed", error=why)


def set_goal(c, sid: int, state: str, *, error: str | None = None, summary: str | None = None,
             artifact: int | None = None, actor: str = "atlas") -> None:
    g = goal_row(c, sid)
    if g["state"] == state and state in ACTIVE_GOAL:
        return
    ts = _app().now_iso()
    final = state in ("done", "failed", "cancelled")
    c.execute("UPDATE mc_goals SET state=?, error=?, summary=COALESCE(?,summary), result_artifact=COALESCE(?,result_artifact),"
              " finished_at=?, updated_at=? WHERE session_id=?",
              (state, clean(error)[:600] if error else None, clean(summary)[:1200] if summary else None, artifact,
               ts if final else None, ts, sid))
    event(c, sid, f"goal.{state}", actor, title=g["title"], error=error)
    if state in ("done", "failed", "awaiting_approval"):
        n = c.execute("SELECT COUNT(*) FROM events WHERE session_id=? AND type=?", (sid, f"goal.{state}")).fetchone()[0]
        body = {"done": f"✅ {g['title']}\n{summary or ''}", "failed": f"⚠️ {g['title']}\nDid not finish: {error}",
                "awaiting_approval": f"🟡 {g['title']}\nWaiting for your approval in Mission Control."}[state]
        notify(c, f"goal-{sid}-{state}-{n}", sid, f"{body.strip()}\n(goal {sid})")
    if state == "done" and summary:
        remember(c, "team", f"{g['title']}: {summary}", "atlas", sid)


def pause_goal(c, sid: int, paused: bool, actor: str) -> None:
    g = goal_row(c, sid)
    if g["state"] not in ACTIVE_GOAL:
        raise _app().HTTPException(409, f"goal is already {g['state']}")
    if bool(g["paused"]) != paused:
        c.execute("UPDATE mc_goals SET paused=?, updated_at=? WHERE session_id=?", (int(paused), _app().now_iso(), sid))
        event(c, sid, "goal.paused" if paused else "goal.resumed", actor)


def cancel_goal(c, sid: int, actor: str, reason: str = "cancelled") -> None:
    g, app = goal_row(c, sid), _app()
    if g["state"] not in ACTIVE_GOAL:
        raise app.HTTPException(409, f"goal is already {g['state']}")
    ts = app.now_iso()
    c.execute("UPDATE tasks SET state='cancelled', error=?, claim_token=NULL, claim_expires_at=NULL, finished_at=?,"
              " updated_at=? WHERE session_id=? AND state NOT IN ('done','failed','cancelled')", (reason, ts, ts, sid))
    c.execute("UPDATE approvals SET state='denied', decided_by='system', decided_at=? WHERE session_id=? AND state='pending'",
              (ts, sid))
    c.execute("UPDATE mc_content SET state='rejected', updated_at=? WHERE session_id=? AND state IN ('in_progress','review')",
              (ts, sid))
    set_goal(c, sid, "cancelled", error=reason, actor=actor)


# ---------- claims ----------
def claim(c) -> dict | None:
    """Atomically take the next runnable task whose agent has capacity. Build tasks are dispatched separately."""
    app = _app()
    busy = dict(c.execute("SELECT m.agent, COUNT(*) FROM tasks t JOIN mc_tasks m ON m.task_id=t.id"
                          " WHERE t.state='running' AND m.kind!='build' GROUP BY m.agent").fetchall())
    for r in runnable(c, builds=False):
        if busy.get(r["agent"], 0) >= TEAM[r["agent"]].concurrency:
            continue
        token, ts = secrets.token_urlsafe(18), app.now_iso()
        c.execute("UPDATE tasks SET state='running', claim_token=?, claimed_by=?, claim_expires_at=?, heartbeat_at=?,"
                  " attempts=attempts+1, error=NULL, updated_at=? WHERE id=? AND state='ready'",
                  (token, r["agent"], app._lease_until(LEASE_S), ts, ts, r["id"]))
        run = start_run(c, r, r["attempts"] + 1)
        event(c, r["session_id"], "task.started", r["agent"], task_id=r["id"], title=r["title"], attempt=r["attempts"] + 1)
        refresh(c, r["session_id"])
        return {**dict(task_row(c, r["id"])), "run_id": run}
    return None


def runnable(c, builds: bool) -> list[sqlite3.Row]:
    return c.execute(
        "SELECT t.*, m.kind, m.agent, m.title, m.brief FROM tasks t JOIN mc_tasks m ON m.task_id=t.id"
        " JOIN mc_goals g ON g.session_id=t.session_id LEFT JOIN mc_agents a ON a.agent=m.agent"
        f" WHERE t.state='ready' AND g.paused=0 AND COALESCE(a.paused,0)=0 AND m.not_before<=? AND m.kind{'=' if builds else '!='}'build'"
        " ORDER BY m.priority DESC, t.id LIMIT 50", (time.time(),)).fetchall()


def start_run(c, t, attempt: int) -> int:
    ts = _app().now_iso()
    return c.execute("INSERT INTO mc_runs (session_id, task_id, agent, attempt, started_at, heartbeat_at) VALUES (?,?,?,?,?,?)",
                     (t["session_id"], t["id"], t["agent"], attempt, ts, ts)).lastrowid


def owns(c, claim_: dict) -> bool:
    """The fence: False once the task was cancelled, requeued, or claimed by someone else."""
    r = c.execute("SELECT state, claim_token FROM tasks WHERE id=?", (claim_["id"],)).fetchone()
    return bool(r and r["state"] == "running" and r["claim_token"] == claim_["claim_token"])


def end_run(c, run_id: int, state: str, error: str | None = None) -> None:
    c.execute("UPDATE mc_runs SET state=?, error=?, finished_at=?, step='' WHERE id=? AND state='running'",
              (state, clean(error)[:1000] if error else None, _app().now_iso(), run_id))


def complete(c, claim_: dict, result: dict) -> None:
    ts = _app().now_iso()
    c.execute("UPDATE tasks SET state='done', result=?, claim_token=NULL, claim_expires_at=NULL, finished_at=?, updated_at=?"
              " WHERE id=?", (clean_json(result), ts, ts, claim_["id"]))
    c.execute("UPDATE mc_tasks SET outage_since=NULL, note='' WHERE task_id=?", (claim_["id"],))
    end_run(c, claim_["run_id"], "done")
    event(c, claim_["session_id"], "task.done", claim_["agent"], task_id=claim_["id"], title=claim_["title"])
    refresh(c, claim_["session_id"])


def fail(c, claim_: dict, error: str, *, retry: bool) -> None:
    """Retry with backoff while attempts remain; otherwise fail the task (softly if others can carry on)."""
    app, tid, sid = _app(), claim_["id"], claim_["session_id"]
    error, ts = clean(error)[:1000], app.now_iso()
    end_run(c, claim_["run_id"], "failed", error)
    if retry and claim_["attempts"] < claim_["max_attempts"]:
        wait = 15 * 3 ** (claim_["attempts"] - 1)
        _requeue(c, tid, wait, f"retrying after: {error}")
        event(c, sid, "task.retry", claim_["agent"], task_id=tid, error=error, attempt=claim_["attempts"], wait_s=wait)
        return
    c.execute("UPDATE tasks SET state='failed', error=?, claim_token=NULL, claim_expires_at=NULL, finished_at=?, updated_at=?"
              " WHERE id=?", (error, ts, ts, tid))
    event(c, sid, "task.failed", claim_["agent"], task_id=tid, title=claim_["title"], error=error)
    refresh(c, sid)


def _requeue(c, tid: int, wait: float, note: str, refund: bool = False) -> None:
    c.execute("UPDATE tasks SET state='ready', claim_token=NULL, claimed_by='', claim_expires_at=NULL, updated_at=?,"
              f" attempts=attempts-{int(refund)} WHERE id=?", (_app().now_iso(), tid))
    c.execute("UPDATE mc_tasks SET not_before=?, note=? WHERE task_id=?", (time.time() + wait, clean(note)[:400], tid))


def release(c, claim_: dict, reason: str) -> None:
    """Hand the task back untouched (goal paused, service stopping): no attempt is used."""
    end_run(c, claim_["run_id"], "released", reason)
    _requeue(c, claim_["id"], 0, reason, refund=True)


def outage(c, claim_: dict, error: str) -> None:
    now = time.time()
    since = c.execute("SELECT outage_since FROM mc_tasks WHERE task_id=?", (claim_["id"],)).fetchone()[0] or now
    if now - since > OUTAGE_LIMIT_S:
        return fail(c, claim_, f"gave up after 24 h: {error}", retry=False)
    end_run(c, claim_["run_id"], "outage", error)
    wait = min(900, max(30, (now - since) / 2))
    _requeue(c, claim_["id"], wait, f"waiting: {error}", refund=True)
    c.execute("UPDATE mc_tasks SET outage_since=? WHERE task_id=?", (since, claim_["id"]))
    event(c, claim_["session_id"], "task.waiting", claim_["agent"], task_id=claim_["id"], reason=error, wait_s=int(wait))


def retry_task(c, tid: int, actor: str) -> None:
    """A human asks for another go at a failed task: it and everything cancelled because of it run again."""
    app, t = _app(), task_row(c, tid)
    g = goal_row(c, t["session_id"])
    if t["state"] not in ("failed", "interrupted") or g["state"] == "cancelled":
        raise app.HTTPException(409, f"task is {t['state']} and its goal is {g['state']}")
    ts = app.now_iso()
    c.execute("UPDATE tasks SET state='ready', error=NULL, finished_at=NULL, claim_token=NULL, max_attempts=attempts+1,"
              " review_state='none', updated_at=? WHERE id=?", (ts, tid))
    c.execute("UPDATE mc_tasks SET not_before=0, outage_since=NULL, note='' WHERE task_id=?", (tid,))
    todo, seen = [tid], {tid}
    while todo:
        for (d,) in c.execute("SELECT d.task_id FROM task_deps d JOIN tasks t ON t.id=d.task_id WHERE d.depends_on=?"
                              " AND t.state='cancelled'", (todo.pop(),)).fetchall():
            if d not in seen:
                seen.add(d); todo.append(d)
                c.execute("UPDATE tasks SET state='pending', error=NULL, finished_at=NULL, updated_at=? WHERE id=?", (ts, d))
    c.execute("UPDATE mc_goals SET state='running', error=NULL, finished_at=NULL, updated_at=? WHERE session_id=?",
              (ts, t["session_id"]))
    event(c, t["session_id"], "task.retry_requested", actor, task_id=tid)
    refresh(c, t["session_id"])


def recover_on_start(c) -> int:
    """After a restart nobody is working. Agent work is read-only until it commits, so it is safe to run again;
    DSH jobs (tasks with an execution) are left to the M2 reconciliation."""
    rows = c.execute("SELECT t.id, t.session_id, m.agent FROM tasks t JOIN mc_tasks m ON m.task_id=t.id"
                     " WHERE t.state IN ('claimed','running') AND t.execution_id IS NULL").fetchall()
    for r in rows:
        _requeue(c, r["id"], 0, "service restarted", refund=True)
        c.execute("UPDATE mc_runs SET state='released', error='service restarted', finished_at=? WHERE task_id=? AND"
                  " state='running'", (_app().now_iso(), r["id"]))
        event(c, r["session_id"], "task.recovered", "system", task_id=r["id"], agent=r["agent"])
    c.execute("UPDATE mc_actions SET state='unknown', updated_at=? WHERE state='applying'", (_app().now_iso(),))
    c.execute("UPDATE mc_outbox SET state='unknown' WHERE state='sending'")
    return len(rows)


def expire_leases(c) -> int:
    rows = c.execute("SELECT t.id FROM tasks t JOIN mc_tasks m ON m.task_id=t.id WHERE t.state='running' AND"
                     " t.claim_expires_at IS NOT NULL AND t.claim_expires_at<?", (_app().now_iso(),)).fetchall()
    for r in rows:
        t = dict(task_row(c, r["id"]))
        run = c.execute("SELECT id FROM mc_runs WHERE task_id=? AND state='running' ORDER BY id DESC", (t["id"],)).fetchone()
        fail(c, {**t, "run_id": run[0] if run else 0}, "the worker stopped responding (lease expired)", retry=True)
    return len(rows)


# ---------- handoffs, artifacts, approvals, memory ----------
def handoff(c, claim_: dict, to: str, kind: str, payload: dict) -> tuple[bool, str]:
    """Validate and record. A rejected handoff is kept as evidence but never served to another agent."""
    try:
        payload, state, reason = contracts.HANDOFFS[kind].model_validate(payload).model_dump(), "accepted", ""
    except ValidationError as e:
        state, reason = "rejected", "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:5])
    text = clean_json(payload)
    c.execute("INSERT INTO mc_handoffs (session_id, task_id, run_id, from_agent, to_agent, kind, payload, sha256, state,"
              " reason, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (claim_["session_id"], claim_["id"], claim_.get("run_id"), claim_["agent"], to, kind, text,
               hashlib.sha256(text.encode()).hexdigest(), state, reason, _app().now_iso()))
    event(c, claim_["session_id"], f"handoff.{state}", claim_["agent"], to=to, kind=kind, task_id=claim_["id"], reason=reason)
    return state == "accepted", reason


def handoffs(c, sid: int, kind: str) -> list[dict]:
    return [{**json.loads(r["payload"]), "_task": r["task_id"]} for r in c.execute(
        "SELECT * FROM mc_handoffs WHERE session_id=? AND kind=? AND state='accepted' ORDER BY id", (sid, kind))]


def add_artifact(c, claim_: dict, kind: str, title: str, content: str, status: str = "draft") -> tuple[int, int]:
    v = c.execute("SELECT COALESCE(MAX(version),0)+1 FROM mc_artifacts WHERE session_id=? AND kind=?",
                  (claim_["session_id"], kind)).fetchone()[0]
    c.execute("UPDATE mc_artifacts SET status='superseded' WHERE session_id=? AND kind=?", (claim_["session_id"], kind))
    aid = c.execute("INSERT INTO mc_artifacts (session_id, task_id, kind, title, content, version, author, status, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?)", (claim_["session_id"], claim_["id"], kind, clean(title)[:200],
                                                    clean(content), v, claim_["agent"], status, _app().now_iso())).lastrowid
    event(c, claim_["session_id"], "artifact.created", claim_["agent"], artifact=aid, kind=kind, version=v)
    return aid, v


def ask_human(c, sid: int, tid: int | None, kind: str, agent: str, title: str, **payload) -> int:
    aid = c.execute("INSERT INTO approvals (session_id, task_id, kind, payload, requested_at) VALUES (?,?,?,?,?)",
                    (sid, tid, kind, clean_json({"title": title, "agent": agent, **payload}), _app().now_iso())).lastrowid
    event(c, sid, "approval.requested", agent, approval_id=aid, kind=kind, title=title)
    return aid


def notify(c, dedupe: str, sid: int | None, text: str) -> None:
    state = "pending" if config.env("MISSION_NOTIFY", "off") != "off" else "held"
    c.execute("INSERT OR IGNORE INTO mc_outbox (dedupe, session_id, text, state, created_at) VALUES (?,?,?,?,?)",
              (dedupe, sid, clean(text)[:900], state, _app().now_iso()))


def remember(c, scope: str, text: str, origin: str, sid: int | None = None) -> int:
    return c.execute("INSERT INTO mc_memory (scope, text, origin, session_id, created_at) VALUES (?,?,?,?,?)",
                     (scope, clean(text)[:700], origin, sid, _app().now_iso())).lastrowid


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[^\W_]{4,}", text.lower())
            if w not in {"what", "with", "that", "this", "from", "about", "which", "have", "does", "into", "their", "they"}}


def recall(c, text: str, limit: int = 3) -> list[str]:
    """The few memory lines that share words with the goal. Simple on purpose: only relevant context is passed on."""
    want = words(text)
    scored = [(len(want & words(r["text"])), r["id"], r["text"]) for r in
              c.execute("SELECT id, text FROM mc_memory ORDER BY id DESC LIMIT 400")]
    return [t for n, _, t in sorted(scored, reverse=True)[:limit] if n >= 2]


def propose(c, agent: str, sid: int | None, title: str, rationale: str, change: str) -> int | None:
    """Agents suggest; people decide. The same open suggestion is recorded once."""
    if c.execute("SELECT 1 FROM mc_proposals WHERE title=? AND state='proposed'", (title,)).fetchone():
        return None
    return c.execute("INSERT INTO mc_proposals (session_id, agent, title, rationale, change, created_at) VALUES (?,?,?,?,?,?)",
                     (sid, agent, clean(title)[:200], clean(rationale)[:1500], clean(change)[:3000], _app().now_iso())).lastrowid


def spent_today(c) -> float:
    day = datetime.now(timezone.utc).date().isoformat()
    return c.execute("SELECT COALESCE(SUM(cost),0) FROM mc_runs WHERE started_at>=?", (day,)).fetchone()[0]
