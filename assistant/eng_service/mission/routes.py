"""HTTP API for Mission Control, mounted at /mission.

Two tokens: the service token (dashboard) can do everything; the optional intake token (Hermes/Telegram) can start, read,
pause and cancel goals. Only a person at the dashboard can approve.
"""
from __future__ import annotations

import hmac
import json
import time
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

import app as eng

from . import config, crew as crew_mod, decisions, ops, store
from .team import TEAM, public

router = APIRouter(prefix="/mission")
FULL = [Depends(eng.auth)]


def intake_auth(authorization: str = Header(default="")) -> str:
    got = authorization.removeprefix("Bearer ").strip().encode()
    if got and hmac.compare_digest(got, eng.TOKEN.encode()):
        return "dashboard"
    limited = config.read_secret(eng.ROOT / "intake-token").encode()
    if got and limited and hmac.compare_digest(got, limited):
        return "telegram"
    raise HTTPException(401, "invalid or missing bearer token")


def _crew() -> "crew_mod.Crew | None":
    return getattr(eng, "_crew", None)


def rows(sql: str, *args) -> list[dict]:
    with eng.read() as c:
        return [dict(r) for r in c.execute(sql, args)]


# ---------- goals ----------
class GoalIn(BaseModel):
    goal: str = Field(min_length=4, max_length=3000)
    kind: Literal["auto", "research", "content", "build", "day_plan"] = "auto"
    depth: Literal["quick", "standard", "deep"] = "standard"
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
    project: str = Field(default="", max_length=100)


GOAL_COLS = ("session_id id, kind, title, goal, source, priority, project, depth, state, paused, summary, error, result_artifact,"
             " created_at, updated_at, finished_at")
PROGRESS = ("(SELECT COUNT(*) FROM tasks t WHERE t.session_id=g.session_id AND t.state!='cancelled') tasks_total,"
            " (SELECT COUNT(*) FROM tasks t WHERE t.session_id=g.session_id AND (t.state='done' OR t.review_state='pending')) tasks_done")


@router.post("/goals", status_code=201)
def create_goal(body: GoalIn, response: Response, who: str = Depends(intake_auth)) -> dict:
    with eng.tx() as c:
        g, dup = store.create_goal(c, body.goal, kind=body.kind, depth=body.depth, priority=body.priority,
                                   project=body.project.strip(), source=who)
    if dup:
        response.status_code = 200
    return {"id": g["session_id"], "title": g["title"], "state": g["state"], "duplicate": dup, "crew_running": _crew() is not None,
            "messages_on": config.env("MISSION_NOTIFY", "off") == "telegram"}


@router.get("/goals", dependencies=[Depends(intake_auth)])
def list_goals(state: str = "all", limit: int = Query(50, ge=1, le=200)) -> dict:
    where, args = ("WHERE g.state IN ('queued','running','awaiting_approval')", []) if state == "active" else \
        ("", []) if state == "all" else ("WHERE g.state=?", [state])
    return {"goals": rows(f"SELECT {GOAL_COLS}, {PROGRESS} FROM mc_goals g {where} ORDER BY g.session_id DESC LIMIT ?", *args, limit)}


@router.get("/goals/{gid}")
def get_goal(gid: int, who: str = Depends(intake_auth)) -> dict:
    with eng.read() as c:
        store.goal_row(c, gid)
    g = rows(f"SELECT {GOAL_COLS}, token_budget, {PROGRESS} FROM mc_goals g WHERE session_id=?", gid)[0]
    arts = rows("SELECT id, task_id, kind, title, version, author, status, review, created_at FROM mc_artifacts WHERE session_id=?"
                " ORDER BY id DESC", gid)
    for a in arts:
        a["review"] = json.loads(a["review"])
    result = rows("SELECT content FROM mc_artifacts WHERE id=?", g["result_artifact"]) if g["result_artifact"] else []
    out = {"goal": g, "result": result[0]["content"] if result else None, "artifacts": arts, "tasks": _tasks("t.session_id=?", [gid]),
           "approvals": _approvals("a.session_id=?", gid)}
    if who == "telegram":
        return out
    used = rows("SELECT COALESCE(SUM(tokens_in),0) t_in, COALESCE(SUM(tokens_out),0) t_out, COALESCE(SUM(cost),0) cost, COUNT(*) runs"
                " FROM mc_runs WHERE session_id=?", gid)[0]
    hand = rows("SELECT id, task_id, from_agent, to_agent, kind, payload, sha256, state, reason, created_at FROM mc_handoffs"
                " WHERE session_id=? ORDER BY id", gid)
    for h in hand:
        h["payload"] = json.loads(h["payload"])
    return {**out, "usage": used, "handoffs": hand,
            "sources": rows("SELECT id, task_id, url, title, provider, published, scope, flagged FROM mc_sources WHERE session_id=?", gid),
            "actions": rows("SELECT id, kind, payload, state, result FROM mc_actions WHERE session_id=?", gid)}


@router.post("/goals/{gid}/{action}")
def goal_action(gid: int, action: Literal["pause", "resume", "cancel"], who: str = Depends(intake_auth)) -> dict:
    with eng.tx() as c:
        if action == "cancel":
            store.cancel_goal(c, gid, who, f"cancelled from {who}")
        else:
            store.pause_goal(c, gid, action == "pause", who)
        g = store.goal_row(c, gid)
        return {"id": gid, "state": g["state"], "paused": bool(g["paused"])}


# ---------- tasks ----------
def _tasks(where: str, args: list, limit: int = 300) -> list[dict]:
    out = rows("SELECT t.id, t.session_id goal_id, g.title goal, g.state goal_state, g.paused, m.kind, m.agent, m.title, m.priority, t.state,"
               " t.review_state, t.attempts, t.max_attempts, t.error, m.note, m.not_before, m.brief, t.result, t.created_at, t.updated_at,"
               " t.finished_at, (SELECT step FROM mc_runs r WHERE r.task_id=t.id AND r.state='running' ORDER BY r.id DESC LIMIT 1) step,"
               " (SELECT group_concat(depends_on) FROM task_deps d WHERE d.task_id=t.id) deps"
               f" FROM tasks t JOIN mc_tasks m ON m.task_id=t.id JOIN mc_goals g ON g.session_id=t.session_id WHERE {where}"
               " ORDER BY t.id DESC LIMIT ?", *args, limit)
    names = {v: k for k, v in store.PRIORITY.items()}
    for t in out:
        t["priority"] = names[t["priority"]]
        t["brief"], t["result"] = json.loads(t["brief"]), json.loads(t["result"]) if t["result"] else None
        t["depends_on"] = [int(x) for x in (t.pop("deps") or "").split(",") if x]
    return out


@router.get("/tasks", dependencies=FULL)
def list_tasks(limit: int = Query(300, ge=1, le=500)) -> dict:
    return {"tasks": _tasks("1=1", [], limit)}


@router.get("/tasks/{tid}", dependencies=FULL)
def get_task(tid: int) -> dict:
    found = _tasks("t.id=?", [tid])
    if not found:
        raise HTTPException(404, f"task {tid} not found")
    runs = rows("SELECT * FROM mc_runs WHERE task_id=? ORDER BY id DESC", tid)
    for r in runs:
        r["calls"] = rows("SELECT tool, input, output, ok, ms, created_at FROM mc_calls WHERE run_id=? ORDER BY id", r["id"])
    return {**found[0], "runs": runs, "executions": rows("SELECT * FROM executions WHERE task_id=? ORDER BY id DESC", tid)}


class TaskPatch(BaseModel):
    priority: Literal["low", "medium", "high", "urgent"]


@router.patch("/tasks/{tid}", dependencies=FULL)
def patch_task(tid: int, body: TaskPatch) -> dict:
    with eng.tx() as c:
        t = store.task_row(c, tid)
        c.execute("UPDATE mc_tasks SET priority=? WHERE task_id=?", (store.PRIORITY[body.priority], tid))
        store.event(c, t["session_id"], "task.priority", config.owner(), task_id=tid, priority=body.priority)
    return get_task(tid)


@router.post("/tasks/{tid}/retry", dependencies=FULL)
def retry_task(tid: int) -> dict:
    with eng.tx() as c:
        store.retry_task(c, tid, config.owner())
    return get_task(tid)


# ---------- approvals and proposals ----------
def _approvals(where: str, *args) -> list[dict]:
    out = rows("SELECT a.id, a.session_id goal_id, g.title goal, a.kind, a.state, a.payload, a.requested_at, a.decided_by, a.decided_at"
               f" FROM approvals a JOIN mc_goals g ON g.session_id=a.session_id WHERE {where} ORDER BY a.id DESC LIMIT 100", *args)
    for a in out:
        a["payload"] = json.loads(a["payload"])
    return out


@router.get("/approvals", dependencies=FULL)
def approvals(state: Literal["pending", "all"] = "pending") -> dict:
    return {"approvals": _approvals("a.state='pending'" if state == "pending" else "1=1"),
            "proposals": rows("SELECT * FROM mc_proposals ORDER BY (state!='proposed'), id DESC LIMIT 100")}


class Decision(BaseModel):
    approved: bool
    note: str = Field(default="", max_length=1500)


@router.post("/approvals/{aid}", dependencies=FULL)
def decide(aid: int, body: Decision) -> dict:
    with eng.tx() as c:
        return decisions.decide(c, aid, body.approved, config.owner(), body.note)


@router.post("/proposals/{pid}", dependencies=FULL)
def decide_proposal(pid: int, body: Decision) -> dict:
    with eng.tx() as c:
        return decisions.decide_proposal(c, pid, body.approved, config.owner())


# ---------- documents and content ----------
@router.get("/artifacts", dependencies=FULL)
def list_artifacts() -> dict:
    return {"artifacts": rows("SELECT a.id, a.session_id goal_id, a.kind, a.title, a.version, a.author, a.status, a.created_at, length(a.content)"
                              " size FROM mc_artifacts a WHERE a.status!='superseded' ORDER BY a.id DESC LIMIT 200")}


@router.get("/artifacts/{aid}", dependencies=FULL)
def get_artifact(aid: int) -> dict:
    found = rows("SELECT * FROM mc_artifacts WHERE id=?", aid)
    if not found:
        raise HTTPException(404, f"document {aid} not found")
    found[0]["review"] = json.loads(found[0]["review"])
    return found[0]


class Rework(BaseModel):
    accepted: bool
    note: str = Field(default="", max_length=1500)


@router.post("/artifacts/{aid}/review", dependencies=FULL)
def review_artifact(aid: int, body: Rework) -> dict:
    """The owner's word on a finished report: accept it, or reopen the goal with a note."""
    with eng.tx() as c:
        a = c.execute("SELECT * FROM mc_artifacts WHERE id=?", (aid,)).fetchone()
        if a is None or a["kind"] != "draft" or a["status"] in ("superseded", "accepted"):
            raise HTTPException(409, "only the latest unaccepted draft can be reviewed")
        g = store.goal_row(c, a["session_id"])
        if g["state"] != "done":
            raise HTTPException(409, "the team is still working on it")
        c.execute("UPDATE mc_artifacts SET status=? WHERE id=?", ("accepted" if body.accepted else "needs_work", aid))
        store.event(c, a["session_id"], "artifact.accepted" if body.accepted else "artifact.returned", config.owner(), artifact=aid)
        if not body.accepted:
            if not body.note.strip():
                raise HTTPException(422, "say what should change")
            decisions.rework(c, g, config.owner(), body.note.strip())
    return get_artifact(aid)


class IdeaIn(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    angle: str = Field(default="", max_length=600)


@router.get("/content", dependencies=FULL)
def list_content() -> dict:
    return {"content": rows("SELECT * FROM mc_content ORDER BY updated_at DESC LIMIT 200")}


@router.post("/content", status_code=201, dependencies=FULL)
def add_idea(body: IdeaIn) -> dict:
    ts = eng.now_iso()
    with eng.tx() as c:
        cid = c.execute("INSERT INTO mc_content (title, angle, author, created_at, updated_at) VALUES (?,?,?,?,?)",
                        (store.clean(body.title.strip()), store.clean(body.angle.strip()), config.owner(), ts, ts)).lastrowid
    return {"id": cid, "state": "idea"}


@router.post("/content/{cid}/{action}", dependencies=FULL)
def content_action(cid: int, action: Literal["start", "reject"]) -> dict:
    with eng.tx() as c:
        r = c.execute("SELECT * FROM mc_content WHERE id=?", (cid,)).fetchone()
        if r is None or r["state"] != "idea":
            raise HTTPException(409, "only an idea can be started or rejected")
        if action == "reject":
            c.execute("UPDATE mc_content SET state='rejected', updated_at=? WHERE id=?", (eng.now_iso(), cid))
            return {"id": cid, "state": "rejected"}
        g, _ = store.create_goal(c, f"{r['title']}. {r['angle']}".strip(), kind="content")
        c.execute("UPDATE mc_content SET state='in_progress', session_id=?, updated_at=? WHERE id=?", (g["session_id"], eng.now_iso(), cid))
        return {"id": cid, "state": "in_progress", "goal_id": g["session_id"]}


# ---------- memory ----------
class MemoryIn(BaseModel):
    text: str = Field(min_length=3, max_length=700)


@router.get("/memory", dependencies=FULL)
def list_memory() -> dict:
    return {"memory": rows("SELECT * FROM mc_memory ORDER BY id DESC LIMIT 200")}


@router.post("/memory", status_code=201, dependencies=FULL)
def add_memory(body: MemoryIn) -> dict:
    with eng.tx() as c:
        return {"id": store.remember(c, "team", body.text.strip(), config.owner())}


@router.delete("/memory/{mid}", dependencies=FULL)
def delete_memory(mid: int) -> dict:
    with eng.tx() as c:
        return {"deleted": c.execute("DELETE FROM mc_memory WHERE id=?", (mid,)).rowcount}


# ---------- schedules ----------
class SchedulePatch(BaseModel):
    enabled: Optional[bool] = None
    spec: Optional[str] = Field(default=None, max_length=40)


def _schedule(c, sid: str) -> dict:
    r = c.execute("SELECT * FROM mc_schedules WHERE id=?", (sid,)).fetchone()
    if r is None:
        raise HTTPException(404, "no such schedule")
    return dict(r)


@router.get("/schedules", dependencies=FULL)
def schedules() -> dict:
    return {"schedules": rows("SELECT * FROM mc_schedules ORDER BY enabled DESC, next_run"), "timezone": str(config.tz())}


@router.patch("/schedules/{sid}", dependencies=FULL)
def patch_schedule(sid: str, body: SchedulePatch) -> dict:
    with eng.tx() as c:
        s = _schedule(c, sid)
        spec = (body.spec or s["spec"]).strip().lower()
        try:
            nxt = ops.next_run(spec, time.time())
        except ValueError as e:
            raise HTTPException(422, str(e))
        on = s["enabled"] if body.enabled is None else int(body.enabled)
        c.execute("UPDATE mc_schedules SET spec=?, enabled=?, next_run=? WHERE id=?", (spec, on, nxt, sid))
        return _schedule(c, sid)


@router.post("/schedules/{sid}/run", dependencies=FULL)
def run_schedule(sid: str) -> dict:
    if _crew() is None:
        raise HTTPException(503, "the crew is not running (MISSION_ENABLED)")
    with eng.read() as c:
        s = _schedule(c, sid)
    return {"id": sid, "result": _crew().ops.run_schedule(s)}


# ---------- team, overview, operations ----------
def _team(c) -> list[dict]:
    live, out = crew_mod.snapshot(c), []
    runs = {r["agent"]: dict(r) for r in c.execute("SELECT agent, COUNT(*) runs, SUM(state='failed') failed, SUM(tokens_in+tokens_out) used FROM"
                                                   " mc_runs GROUP BY agent")}
    model = {r["agent"]: r["model"] for r in c.execute("SELECT agent, model, MAX(id) FROM mc_runs WHERE model!='' GROUP BY agent")}
    nxt = {r["agent"]: r["n"] for r in c.execute("SELECT agent, MIN(next_run) n FROM mc_schedules WHERE enabled=1 GROUP BY agent")}
    health = c.execute("SELECT MIN(ok) ok, MAX(checked_at) at FROM mc_health WHERE detail!='not configured'").fetchone()
    for key in TEAM:
        a = {**public(key), **live[key], "stats": runs.get(key, {"runs": 0, "failed": 0, "used": 0}), "model": model.get(key, ""),
             "next_run": nxt.get(key)}
        if key == "pulse" and health["at"]:
            a["last_run"] = {"state": "done" if health["ok"] else "failed", "finished_at": health["at"], "error": None}
            if not health["ok"]:
                a["state"], a["note"] = "waiting", "a health check failed"
        out.append(a)
    return out


@router.get("/overview", dependencies=FULL)
def overview() -> dict:
    """One cheap call the dashboard repeats: team state, counts, approvals, and where the event feed is."""
    cr = _crew()
    with eng.read() as c:
        goals = dict(c.execute("SELECT state, COUNT(*) FROM mc_goals GROUP BY state").fetchall())
        pend = c.execute("SELECT COUNT(*) FROM approvals a JOIN mc_goals g ON g.session_id=a.session_id WHERE a.state='pending'").fetchone()[0]
        prop = c.execute("SELECT COUNT(*) FROM mc_proposals WHERE state='proposed'").fetchone()[0]
        last = c.execute("SELECT COALESCE(MAX(rowid),0) FROM events").fetchone()[0]
        team = _team(c)
    return {"owner": config.owner(), "crew_running": bool(cr and time.time() - cr.last_tick < 60), "goals": goals, "approvals": pend,
            "proposals": prop, "team": team, "last_event": last}


@router.post("/agents/{key}/{action}", dependencies=FULL)
def agent_action(key: str, action: Literal["pause", "resume"]) -> dict:
    if key not in TEAM:
        raise HTTPException(404, "no such agent")
    with eng.tx() as c:
        c.execute("INSERT INTO mc_agents (agent, paused, updated_at) VALUES (?,?,?) ON CONFLICT(agent) DO UPDATE SET paused=excluded.paused,"
                  " updated_at=excluded.updated_at", (key, int(action == "pause"), eng.now_iso()))
    return {"agent": key, "paused": action == "pause"}


@router.get("/feed", dependencies=FULL)
def feed(after: int = Query(0, ge=0), goal: Optional[int] = None, limit: int = Query(100, ge=1, le=500)) -> dict:
    """Events of all goals in order. after=0 returns the most recent ones; otherwise everything newer than the cursor."""
    where = "WHERE e.rowid>?" + (" AND e.session_id=?" if goal else "")
    args = [after] + ([goal] if goal else [])
    order = "DESC" if after == 0 else "ASC"
    out = rows("SELECT e.rowid id, e.session_id goal_id, g.title goal, e.type, e.actor, e.payload, e.created_at FROM events e JOIN mc_goals g ON"
               f" g.session_id=e.session_id {where} ORDER BY e.rowid {order} LIMIT ?", *args, limit)
    if after == 0:
        out.reverse()
    for e in out:
        e["payload"] = json.loads(e["payload"])
    return {"events": out, "cursor": out[-1]["id"] if out else after}


@router.get("/ops", dependencies=FULL)
def operations() -> dict:
    with eng.read() as c:
        stuck = ops.find_stuck(c)
    return {"health": rows("SELECT * FROM mc_health ORDER BY ok, component"), "stuck": stuck,
            "runs": rows("SELECT r.id, r.session_id goal_id, r.task_id, m.title, r.agent, r.attempt, r.state, r.model, r.tokens_in t_in,"
                         " r.tokens_out t_out, r.cost, r.error, r.started_at, r.finished_at FROM mc_runs r JOIN mc_tasks m ON m.task_id=r.task_id"
                         " ORDER BY r.id DESC LIMIT 100"),
            "usage": rows("SELECT substr(started_at,1,10) day, agent, COUNT(*) runs, SUM(state='failed') failed, SUM(tokens_in) t_in,"
                          " SUM(tokens_out) t_out, SUM(cost) cost FROM mc_runs GROUP BY day, agent ORDER BY day DESC LIMIT 80"),
            "messages": rows("SELECT id, session_id goal_id, text, state, error, created_at, sent_at FROM mc_outbox ORDER BY id DESC LIMIT 30"),
            "notify": config.env("MISSION_NOTIFY", "off")}
