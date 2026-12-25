"""What a human decision does. Only the dashboard's full token reaches this; the Telegram intake token cannot."""
from __future__ import annotations

import json

from . import agents, store
from .contracts import Brief, Budget

RULES = ("\n\nPython with the test tools is /opt/atlas-dev/bin/python (for example: /opt/atlas-dev/bin/python -m pytest -q). Think about edge"
         " cases and test them. Commit your work on the current branch. Never merge or push.")


def decide(c, aid: int, approved: bool, by: str, note: str = "") -> dict:
    app = store._app()
    a = c.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
    if a is None:
        raise app.HTTPException(404, f"approval {aid} not found")
    if a["state"] != "pending":
        raise app.HTTPException(409, f"already {a['state']}")
    sid, p, note = a["session_id"], json.loads(a["payload"]), note.strip()[:1500]
    g = store.goal_row(c, sid)
    c.execute("UPDATE approvals SET state=?, decided_by=?, decided_at=? WHERE id=?",
              ("approved" if approved else "denied", by, app.now_iso(), aid))
    store.event(c, sid, "approval.decided", by, approval_id=aid, kind=a["kind"], approved=approved, note=note)
    {"build_plan": _build_plan, "build_result": _build_result, "content": _text, "report": _text,
     "pa_actions": _actions}[a["kind"]](c, g, a, p, approved, by, note)
    store.refresh(c, sid)
    return dict(c.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone())


def _rounds(c, sid: int, prefix: str) -> int:
    return c.execute("SELECT COUNT(*) FROM tasks WHERE session_id=? AND idem_key LIKE ?", (sid, prefix + "%")).fetchone()[0]


def _build_plan(c, g, a, p, ok, by, note):
    sid = g["session_id"]
    n = _rounds(c, sid, "build")          # build_plan rows and build rows share the counter: only uniqueness matters
    if ok:
        plan = store.handoffs(c, sid, "build_plan")[-1]
        text = (plan["objective"] + "\n\nSteps:\n" + "\n".join(f"- {s}" for s in plan["steps"]) + "\n\nIt is done when:\n"
                + "\n".join(f"- {s}" for s in plan["acceptance"]))
        rules = RULES + (f"\nVERIFY: {plan['verify']}" if plan.get("verify") else "")
        text = text[:4000 - len(rules)] + rules               # a long plan may lose its tail, never the rules
        store.add_task(c, sid, "build", plan["title"], Brief(
            objective=text, expected_output="Committed changes on the job's own branch", tools=["dsh"],
            budget=Budget(tool_calls=0, seconds=2700, sources=0), stop_when=["the acceptance checks pass", "time is up"]),
            idem_key=f"build-{n}", max_attempts=1)
        c.execute("UPDATE mc_artifacts SET status='accepted' WHERE id=?", (p["artifact"],))
    elif note:
        store.add_task(c, sid, "build_plan", "Rework the build plan", Brief(
            objective=g["goal"], expected_output="A corrected plan", budget=Budget(tool_calls=0, seconds=240, sources=0),
            context={"note": note}), idem_key=f"build_plan-{n}")
    else:
        store.cancel_goal(c, sid, by, "build plan rejected")


def _build_result(c, g, a, p, ok, by, note):
    import executions
    sid = g["session_id"]
    t = c.execute("SELECT t.id FROM tasks t JOIN mc_tasks m ON m.task_id=t.id WHERE t.session_id=? AND m.kind='build'"
                  " AND t.state='running' AND t.review_state='pending' ORDER BY t.id DESC", (sid,)).fetchone()
    if t is not None:
        executions.record_review(c, t["id"], "approved" if ok else "rejected", by)
    c.execute("UPDATE mc_artifacts SET status=? WHERE id=?", ("accepted" if ok else "rejected", p["artifact"]))
    if ok:
        store.set_goal(c, sid, "done", summary=f"Accepted. The change is on branch {p['branch']} on VM 2; nothing was merged.",
                       artifact=p["artifact"], actor=by)
    elif note:
        n = _rounds(c, sid, "build")
        store.add_task(c, sid, "build_plan", "Plan the fixes", Brief(
            objective=g["goal"], expected_output="A plan that fixes the rejected result",
            budget=Budget(tool_calls=0, seconds=240, sources=0), context={"note": note}), idem_key=f"build_plan-{n}")


def _text(c, g, a, p, ok, by, note):
    sid = g["session_id"]
    c.execute("UPDATE mc_artifacts SET status=? WHERE id=?", ("accepted" if ok else "needs_work", p["artifact"]))
    if ok:
        art = c.execute("SELECT content FROM mc_artifacts WHERE id=?", (p["artifact"],)).fetchone()
        c.execute("UPDATE mc_content SET state='approved', updated_at=? WHERE session_id=?", (store._app().now_iso(), sid))
        store.set_goal(c, sid, "done", summary=agents.lead(art["content"]), artifact=p["artifact"], actor=by)
    elif note:
        rework(c, g, by, note)
    else:
        store.cancel_goal(c, sid, by, "draft rejected")


def rework(c, g, by: str, note: str) -> None:
    """Send a draft back with a person's note. The new version gets its own review round."""
    sid = g["session_id"]
    n = _rounds(c, sid, "write-") + 1
    if g["state"] in ("done", "failed"):
        c.execute("UPDATE mc_goals SET state='running', finished_at=NULL, error=NULL WHERE session_id=?", (sid,))
        store.event(c, sid, "goal.reopened", by, note=note)
    c.execute("UPDATE mc_content SET state='in_progress' WHERE session_id=?", (sid,))
    agents.add_write(c, sid, g["goal"], g["kind"], n, [], note=f"The owner asks: {note}")


def _actions(c, g, a, p, ok, by, note):
    sid = g["session_id"]
    if ok:
        for i, act in enumerate(p["actions"]):
            c.execute("INSERT OR IGNORE INTO mc_actions (session_id, approval_id, idx, kind, payload, updated_at) VALUES (?,?,?,?,?,?)",
                      (sid, a["id"], i, act["kind"], store.clean_json(act), store._app().now_iso()))
    art = p["artifact"]
    store.set_goal(c, sid, "done", summary=g["summary"] + (" Suggested items approved." if ok else " Suggested items not added."),
                   artifact=art, actor=by)


def decide_proposal(c, pid: int, accept: bool, by: str) -> dict:
    app = store._app()
    p = c.execute("SELECT * FROM mc_proposals WHERE id=?", (pid,)).fetchone()
    if p is None:
        raise app.HTTPException(404, f"proposal {pid} not found")
    if p["state"] != "proposed":
        raise app.HTTPException(409, f"already {p['state']}")
    goal = None
    if accept:        # accepting starts a build goal, which still needs its plan and its result approved
        goal = store.create_goal(c, f"{p['title']}. {p['change']}", kind="build", source="proposal", source_ref=str(pid))[0]["session_id"]
    c.execute("UPDATE mc_proposals SET state=?, goal_id=?, decided_by=?, decided_at=? WHERE id=?",
              ("accepted" if accept else "rejected", goal, by, app.now_iso(), pid))
    return dict(c.execute("SELECT * FROM mc_proposals WHERE id=?", (pid,)).fetchone())
