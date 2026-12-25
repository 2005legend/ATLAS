"""Goals end to end with scripted parts: research, content, day plan and build."""
from __future__ import annotations

import json

import app as eng
import bridge_client
import executions
from mission import llm, pa
from mission_testkit import INTAKE, kit  # noqa: F401


def test_research_goal_runs_through_the_whole_team(kit):
    gid = kit.goal()
    kit.go()
    g = kit.get(gid)
    assert g["goal"]["state"] == "done", g["goal"]["error"]
    assert [t["agent"] for t in kit.tasks(gid)] == ["atlas", "scout", "scout", "scout", "sage", "quill", "argus"]
    assert all(t["state"] == "done" and t["brief"]["stop_when"] and t["brief"]["expected_output"] for t in g["tasks"])
    assert [h["kind"] for h in g["handoffs"]] == ["intake"] + ["findings"] * 3 + ["comparison", "draft", "verdict"]
    assert all(h["state"] == "accepted" and len(h["sha256"]) == 64 for h in g["handoffs"])
    assert len(g["sources"]) == 3                                  # the same page found by three scouts is stored once
    assert "## Sources" in g["result"] and "https://b.example/two" in g["result"] and "disagree" in g["result"]
    assert next(h for h in g["handoffs"] if h["kind"] == "comparison")["payload"]["disagreements"][0]["topic"] == "Accuracy"
    assert g["artifacts"][0]["status"] == "reviewed" and g["usage"]["t_in"] > 0
    assert "71 percent" in kit.call("GET", "/memory")["memory"][0]["text"]


def test_auto_kind_is_classified_and_near_duplicate_investigations_are_dropped(kit):
    same = {"title": "One more", "question": "How accurate are small models on reasoning benchmarks today?", "providers": ["arxiv"]}
    first = kit.llm._intake("Requested kind: auto")
    kit.llm.script["intake"] = [{**first, "investigations": [first["investigations"][0], same]}]
    gid = kit.goal(kind="auto")
    kit.go()
    assert kit.get(gid)["goal"]["kind"] == "research" and len(kit.tasks(gid, "investigate")) == 1


def test_draft_with_an_invented_source_is_sent_back_and_fixed(kit):
    kit.llm.script["write"] = ["Small models reach 71 percent accuracy, which is widely accepted by now [1]. Sources disagree [9]."]
    gid = kit.goal()
    kit.go()
    g = kit.get(gid)
    assert g["goal"]["state"] == "done" and [t["title"] for t in kit.tasks(gid, "write")][1].startswith("Revise")
    assert "[9]" not in g["result"] and [a["version"] for a in g["artifacts"]] == [2, 1]
    assert "never collected" in [u for r, u in kit.llm.calls if r == "write"][1]


def test_draft_that_never_passes_goes_to_a_person_who_can_send_it_back(kit):
    bad = {"verdict": "revise", "issues": [{"where": "x", "problem": "71 is not in the quote", "severity": "high"}], "summary": "No."}
    kit.llm.script["review"] = [bad, bad, bad]
    gid = kit.goal()
    kit.go()
    assert kit.state(gid) == "awaiting_approval" and len(kit.tasks(gid, "write")) == 3
    a = kit.pending()[0]
    assert a["kind"] == "report" and a["payload"]["issues"]
    kit.decide(a["id"], False, "Shorter please")
    kit.go()
    assert kit.state(gid) == "done" and "Shorter please" in [u for r, u in kit.llm.calls if r == "write"][-1]


def test_owner_can_reopen_or_accept_a_finished_report(kit):
    gid = kit.goal()
    kit.go()
    aid = kit.get(gid)["goal"]["result_artifact"]
    kit.call("POST", f"/artifacts/{aid}/review", 422, json={"accepted": False})
    kit.call("POST", f"/artifacts/{aid}/review", json={"accepted": False, "note": "Add the cost"})
    assert kit.state(gid) == "running"
    kit.go()
    new = kit.get(gid)["goal"]["result_artifact"]
    assert new != aid and kit.state(gid) == "done"
    assert kit.call("POST", f"/artifacts/{new}/review", json={"accepted": True})["status"] == "accepted"


def test_content_needs_human_approval(kit):
    cid = kit.call("POST", "/content", 201, json={"title": "Small models post", "angle": "For students"})["id"]
    gid = kit.call("POST", f"/content/{cid}/start")["goal_id"]
    kit.go()
    assert kit.state(gid) == "awaiting_approval" and kit.call("GET", "/content")["content"][0]["state"] == "review"
    kit.decide(kit.pending()[0]["id"], True)
    assert kit.state(gid) == "done" and [c["state"] for c in kit.call("GET", "/content")["content"]] == ["approved"]


def test_day_plan_changes_nothing_until_approved_and_applies_each_item_once(kit):
    gid = kit.goal("Plan my day", kind="day_plan")
    kit.go()
    assert kit.state(gid) == "awaiting_approval" and kit.pa.writes == []
    kit.decide(kit.pending()[0]["id"], True)
    for _ in range(3):
        kit.crew.tick()
    assert kit.pa.writes == [("/tasks", {"title": "Buy printer paper", "due": "tomorrow 10am"}),
                             ("/reminders", {"text": "Submit lab report", "when": "today 9pm"})]
    assert kit.state(gid) == "done" and [a["state"] for a in kit.get(gid)["actions"]] == ["applied", "applied"]


def test_day_plan_denied_writes_nothing(kit):
    gid = kit.goal("Plan my day", kind="day_plan")
    kit.go()
    kit.decide(kit.pending()[0]["id"], False)
    kit.crew.tick()
    assert kit.state(gid) == "done" and kit.pa.writes == []


def test_uncertain_write_is_never_repeated_and_unreachable_is(kit):
    gid = kit.goal("Plan my day", kind="day_plan")
    kit.go()
    kit.decide(kit.pending()[0]["id"], True)
    kit.pa.fail = [llm.Outage("down"), pa.Ambiguous("timeout")]
    for _ in range(4):
        kit.crew.tick()
    assert [a["state"] for a in kit.get(gid)["actions"]] == ["unknown", "applied"] and len(kit.pa.writes) == 1


class FakeBridge:
    def __init__(self):
        self.jobs, self.cancelled = {}, []

    def submit(self, spec):
        jid = bridge_client.job_id_for(spec["task_id"], spec["attempt"])
        self.jobs[jid] = {"state": "running", "spec": spec}
        return {"job_id": jid, "state": "queued"}

    def diff(self, job_id, include_untracked=False):
        return {"files": [{"path": "app.py", "status": "M", "additions": 2, "deletions": 0}], "untracked": [], "digest": "d"}   # as the real one

    patch = "+@app.get('/version')\n+KEY = 'super-secret-gateway-key-123'\n"

    def download(self, job_id, kind, dest):
        if self.patch is None:
            raise bridge_client.BridgeNotFound(404, "no snapshot")
        dest.write_text(self.patch)
        return {"path": str(dest)}

    def cancel(self, job_id):
        self.cancelled.append(job_id)
        return {}


def finish(gid, state="completed", code=0):
    with eng.tx() as c:
        ex = c.execute("SELECT * FROM executions WHERE session_id=? ORDER BY id DESC", (gid,)).fetchone()
        executions.apply_terminal(c, ex, state, exit_code=code)


def test_build_waits_for_plan_approval_then_result_approval(kit):
    gid = kit.goal("Add a version endpoint", kind="build")
    kit.go()
    assert kit.state(gid) == "awaiting_approval" and not kit.tasks(gid, "build")
    kit.decide(kit.pending()[0]["id"], True)
    kit.crew.tick()
    t = kit.tasks(gid, "build")[0]
    assert t["state"] == "ready" and "not configured" in t["note"] and t["attempts"] == 0        # no bridge: wait, do not fail
    eng._bridge = FakeBridge()
    kit.now()
    kit.crew.tick()
    assert kit.tasks(gid, "build")[0]["state"] == "running" and "Never merge or push" in kit.sql(
        "SELECT objective FROM tasks WHERE id=?", t["id"])[0]["objective"]
    finish(gid)
    kit.go()
    a = kit.pending()[0]
    assert a["kind"] == "build_result" and a["payload"]["branch"] == f"eng/s{gid}-t{t['id']}-a1" and kit.state(gid) == "awaiting_approval"
    diff = kit.call("GET", f"/artifacts/{a['payload']['artifact']}")["content"]
    assert "/version" in diff and "super-secret" not in diff
    kit.decide(a["id"], True)
    assert kit.state(gid) == "done" and kit.tasks(gid, "build")[0]["state"] == "done"


def test_a_change_nobody_can_read_is_not_passed_on_as_reviewed(kit):
    eng._bridge = FakeBridge()
    eng._bridge.patch = None
    gid = kit.goal("Add a version endpoint", kind="build")
    kit.go()
    kit.decide(kit.pending()[0]["id"], True)
    kit.crew.tick()
    finish(gid)
    kit.go()
    assert kit.pending() == [] and "cannot be reviewed" in kit.tasks(gid, "review_build")[0]["error"] and kit.state(gid) == "failed"


def test_a_very_long_plan_never_loses_the_rules(kit):
    kit.llm.script["build_plan"] = [{"title": "Long", "objective": "x" * 3400, "steps": ["y" * 200] * 6, "acceptance": ["z" * 200], "risks": [],
                                        "verify": "cd x &&\n pytest -q"}]
    gid = kit.goal("Something long", kind="build")
    kit.go()
    kit.decide(kit.pending()[0]["id"], True)
    text = kit.sql("SELECT objective FROM tasks WHERE session_id=? AND role='forge'", gid)[0]["objective"]
    assert len(text) <= 4000 and text.endswith("Never merge or push.\nVERIFY: cd x && pytest -q")


def test_failed_build_fails_the_goal_and_can_be_retried_as_a_new_job(kit):
    eng._bridge = FakeBridge()
    gid = kit.goal("Add a version endpoint", kind="build")
    kit.go()
    kit.decide(kit.pending()[0]["id"], True)
    kit.crew.tick()
    finish(gid, "failed", 2)
    kit.crew.tick()
    assert kit.state(gid) == "failed"
    kit.call("POST", f"/tasks/{kit.tasks(gid, 'build')[0]['id']}/retry")
    kit.crew.tick()
    jobs = kit.sql("SELECT job_id, state FROM executions WHERE session_id=?", gid)
    assert len({j["job_id"] for j in jobs}) == 2 and jobs[-1]["state"] == "queued" and kit.state(gid) == "running"
    finish(gid)
    kit.go()
    assert kit.pending()[0]["payload"]["branch"].endswith("-a2")


def test_cancelling_a_build_cancels_the_job_on_the_bridge(kit):
    eng._bridge = bridge = FakeBridge()
    gid = kit.goal("Add a version endpoint", kind="build")
    kit.go()
    kit.decide(kit.pending()[0]["id"], True)
    kit.crew.tick()
    kit.call("POST", f"/goals/{gid}/cancel")
    kit.crew.tick()
    kit.crew.tick()
    assert len(bridge.cancelled) == 1 and kit.state(gid) == "cancelled"


def test_telegram_token_can_start_and_read_but_never_approve(kit):
    r = kit.call("POST", "/goals", 201, headers=INTAKE, json={"goal": "Plan my day", "kind": "day_plan"})
    kit.go()
    seen = kit.call("GET", f"/goals/{r['id']}", headers=INTAKE)
    assert seen["goal"]["source"] == "telegram" and seen["approvals"] and "handoffs" not in seen
    aid = seen["approvals"][0]["id"]
    kit.call("POST", f"/approvals/{aid}", 401, headers=INTAKE, json={"approved": True})
    assert kit.http.post(f"/approvals/{aid}/decide", headers=INTAKE, json={"approved": True, "by": "x"}).status_code == 401
    for path in ("/overview", "/tasks", "/ops", "/approvals", "/memory", "/feed"):
        kit.call("GET", path, 401, headers=INTAKE)
    kit.call("GET", "/goals", 401, headers={})


def test_m1_approval_route_cannot_bypass_mission_effects(kit):
    kit.goal("Plan my day", kind="day_plan")
    kit.go()
    from mission_testkit import FULL
    r = kit.http.post(f"/approvals/{kit.pending()[0]['id']}/decide", headers=FULL, json={"approved": True, "by": "x"})
    assert r.status_code == 409 and "/mission/approvals" in r.text


def test_proposal_is_only_a_suggestion_until_accepted(kit):
    for i in range(4):
        kit.sql("INSERT INTO mc_runs (session_id, task_id, agent, attempt, state, error, started_at) VALUES (1,?,'scout',1,'failed',"
                "'no usable evidence',?)", i, eng.now_iso())
    kit.crew.ops.check_health()
    kit.crew.ops.check_health()
    ps = kit.call("GET", "/approvals")["proposals"]
    assert len(ps) == 1 and ps[0]["state"] == "proposed" and kit.call("GET", "/goals")["goals"] == []
    done = kit.call("POST", f"/proposals/{ps[0]['id']}", json={"approved": True})
    kit.go()
    assert kit.state(done["goal_id"]) == "awaiting_approval"       # the accepted idea still needs its plan approved
    assert json.dumps(kit.call("GET", "/overview"))
