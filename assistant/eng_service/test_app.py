"""Tests for the engineering-orchestrator service.
Run: ENG_ROOT=<tmp dir with a token file> python -m pytest -q
"""
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

_tmp = Path(os.environ.get("ENG_ROOT") or tempfile.mkdtemp())
(_tmp / "token").write_text("eng-test-token\n")
os.environ["ENG_ROOT"] = str(_tmp)

import pytest  # noqa: E402
import uvicorn  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as eng  # noqa: E402

H = {"Authorization": "Bearer eng-test-token"}


@pytest.fixture(scope="module")
def client():
    with TestClient(eng.app) as c:
        yield c


def _session(client, title="test session"):
    r = client.post("/sessions", headers=H, json={"title": title, "repo": "demo", "base_branch": "main"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _task(client, sid, **kw):
    kw.setdefault("objective", "do the work")
    return client.post(f"/sessions/{sid}/tasks", headers=H, json=kw)


def _claim(client, sid, **kw):
    return client.post(f"/sessions/{sid}/tasks/claim", headers=H, json=kw)


def _events(client, sid, after=0):
    return client.get(f"/sessions/{sid}/events?after={after}", headers=H).json()["events"]


# ---------- auth and sessions ----------
def test_auth_required(client):
    assert client.get("/sessions").status_code == 401
    assert client.get("/health").status_code == 200
    assert client.get("/health").json()["service"] == "atlas-eng"


def test_session_create_list_get(client):
    sid = _session(client, "Jarvis build")
    got = client.get(f"/sessions/{sid}", headers=H).json()
    assert got["title"] == "Jarvis build" and got["state"] == "open" and got["last_seq"] >= 1
    listed = client.get("/sessions", headers=H).json()["sessions"]
    assert any(s["id"] == sid for s in listed)
    assert client.get("/sessions/999999", headers=H).status_code == 404


def test_task_counts_in_session(client):
    sid = _session(client)
    _task(client, sid)
    got = client.get(f"/sessions/{sid}", headers=H).json()
    assert got["task_counts"].get("ready") == 1 and got["open_tasks"] == 1


def test_cancel_session_cancels_tasks_and_blocks_new_ones(client):
    sid = _session(client)
    a = _task(client, sid).json()["task"]["id"]
    b = _task(client, sid, depends_on=[a]).json()["task"]["id"]
    r = client.post(f"/sessions/{sid}/cancel", headers=H)
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    assert client.get(f"/tasks/{a}", headers=H).json()["state"] == "cancelled"
    assert client.get(f"/tasks/{b}", headers=H).json()["state"] == "cancelled"
    assert client.post(f"/sessions/{sid}/tasks", headers=H, json={"objective": "late"}).status_code == 409
    assert client.post(f"/sessions/{sid}/cancel", headers=H).json()["state"] == "cancelled"  # idempotent


# ---------- task graph ----------
def test_dependency_keeps_task_pending_until_done(client):
    sid = _session(client)
    a = _task(client, sid, objective="first").json()["task"]
    b = _task(client, sid, objective="second", depends_on=[a["id"]]).json()["task"]
    assert a["state"] == "ready" and b["state"] == "pending"
    claimed = _claim(client, sid).json()["task"]
    assert claimed["id"] == a["id"]
    client.post(f"/tasks/{a['id']}/complete", headers=H, json={"token": claimed["claim_token"]})
    assert client.get(f"/tasks/{b['id']}", headers=H).json()["state"] == "ready"


def test_dependency_added_later_blocks_task(client):
    sid = _session(client)
    b = _task(client, sid, objective="dependent").json()["task"]
    a = _task(client, sid, objective="prerequisite").json()["task"]
    r = client.post(f"/tasks/{b['id']}/deps", headers=H, json={"depends_on": [a["id"]]})
    assert r.status_code == 200 and r.json()["state"] == "pending"
    claimed = _claim(client, sid, role="engineer").json()["task"]
    assert claimed["id"] != b["id"]  # b is blocked; only a is claimable
    client.post(f"/tasks/{a['id']}/complete", headers=H, json={"token": claimed["claim_token"]})
    assert client.get(f"/tasks/{b['id']}", headers=H).json()["state"] == "ready"


def test_cycles_are_rejected(client):
    sid = _session(client)
    a = _task(client, sid, objective="a").json()["task"]["id"]
    b = _task(client, sid, objective="b", depends_on=[a]).json()["task"]["id"]
    r = client.post(f"/tasks/{a}/deps", headers=H, json={"depends_on": [b]})
    assert r.status_code == 409 and "cycle" in r.json()["detail"]
    assert client.post(f"/tasks/{a}/deps", headers=H, json={"depends_on": [a]}).status_code == 422


def test_dependency_must_be_in_same_session(client):
    s1, s2 = _session(client), _session(client)
    a = _task(client, s1).json()["task"]["id"]
    b = _task(client, s2).json()["task"]["id"]
    assert client.post(f"/tasks/{b}/deps", headers=H, json={"depends_on": [a]}).status_code == 422
    assert client.post(f"/sessions/{s2}/tasks", headers=H,
                       json={"objective": "x", "depends_on": [a]}).status_code == 422


def test_idempotent_task_create(client):
    sid = _session(client)
    first = _task(client, sid, idem_key="step-1")
    second = _task(client, sid, idem_key="step-1")
    assert first.status_code == 201 and second.status_code == 200
    assert second.json()["duplicate"] is True
    assert first.json()["task"]["id"] == second.json()["task"]["id"]
    assert client.get(f"/sessions/{sid}/tasks", headers=H).json()["count"] == 1


# ---------- claims and leases ----------
def test_claim_is_atomic_under_concurrency(client):
    sid = _session(client)
    tid = _task(client, sid).json()["task"]["id"]
    got = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        got.append(eng.claim_task(sid))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [g["task"] for g in got if g["task"]]
    assert len(winners) == 1 and winners[0]["id"] == tid


def test_claim_filter_by_role_and_empty(client):
    sid = _session(client)
    rev = _task(client, sid, role="reviewer").json()["task"]["id"]
    eng_task = _task(client, sid, role="engineer").json()["task"]["id"]
    first = _claim(client, sid, role="reviewer").json()["task"]
    assert first["id"] == rev
    second = _claim(client, sid).json()["task"]
    assert second["id"] == eng_task
    assert _claim(client, sid).json()["task"] is None


def test_heartbeat_moves_to_running_and_wrong_token_is_rejected(client):
    sid = _session(client)
    tid = _task(client, sid).json()["task"]["id"]
    claimed = _claim(client, sid, lease_s=5).json()["task"]
    hb = client.post(f"/tasks/{tid}/heartbeat", headers=H,
                     json={"token": claimed["claim_token"], "lease_s": 300})
    assert hb.status_code == 200
    task = hb.json()
    assert task["state"] == "running"
    assert task["claim_expires_at"] > claimed["claim_expires_at"]
    bad = client.post(f"/tasks/{tid}/heartbeat", headers=H, json={"token": "wrong-token-123"})
    assert bad.status_code == 409


def test_expired_lease_is_requeued_with_bumped_attempts(client):
    sid = _session(client)
    tid = _task(client, sid, max_attempts=3).json()["task"]["id"]
    _claim(client, sid)
    with eng.tx() as c:
        c.execute("UPDATE tasks SET claim_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (tid,))
    again = _claim(client, sid).json()["task"]
    assert again["id"] == tid and again["attempts"] == 2
    assert any(e["type"] == "task.requeued" for e in _events(client, sid))


def test_expired_lease_after_max_attempts_fails_and_cascades(client):
    sid = _session(client)
    tid = _task(client, sid, max_attempts=1).json()["task"]["id"]
    child = _task(client, sid, depends_on=[tid]).json()["task"]["id"]
    _claim(client, sid)
    with eng.tx() as c:
        c.execute("UPDATE tasks SET claim_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (tid,))
    assert _claim(client, sid).json()["task"] is None
    assert client.get(f"/tasks/{tid}", headers=H).json()["state"] == "failed"
    assert client.get(f"/tasks/{child}", headers=H).json()["state"] == "cancelled"


def test_complete_requires_the_claim_token(client):
    sid = _session(client)
    tid = _task(client, sid).json()["task"]["id"]
    claimed = _claim(client, sid).json()["task"]
    assert client.post(f"/tasks/{tid}/complete", headers=H, json={"token": "nope-nope-nope"}).status_code == 409
    ok = client.post(f"/tasks/{tid}/complete", headers=H,
                     json={"token": claimed["claim_token"], "result": {"sha": "abc123"}})
    assert ok.status_code == 200 and ok.json()["state"] == "done" and ok.json()["result"] == {"sha": "abc123"}
    assert client.post(f"/tasks/{tid}/complete", headers=H,
                       json={"token": claimed["claim_token"]}).status_code == 409


def test_failure_cancels_dependents_transitively(client):
    sid = _session(client)
    a = _task(client, sid, objective="a").json()["task"]["id"]
    b = _task(client, sid, objective="b", depends_on=[a]).json()["task"]["id"]
    d = _task(client, sid, objective="c", depends_on=[b]).json()["task"]["id"]
    claimed = _claim(client, sid).json()["task"]
    r = client.post(f"/tasks/{a}/fail", headers=H, json={"token": claimed["claim_token"], "error": "tests failed"})
    assert r.json()["state"] == "failed" and r.json()["error"] == "tests failed"
    assert client.get(f"/tasks/{b}", headers=H).json()["state"] == "cancelled"
    assert client.get(f"/tasks/{d}", headers=H).json()["state"] == "cancelled"


def test_task_cancel_cascades_and_is_idempotent(client):
    sid = _session(client)
    a = _task(client, sid, objective="a").json()["task"]["id"]
    b = _task(client, sid, objective="b", depends_on=[a]).json()["task"]["id"]
    r = client.post(f"/tasks/{a}/cancel", headers=H, json={"reason": "superseded"})
    assert r.json()["state"] == "cancelled" and r.json()["error"] == "superseded"
    assert client.get(f"/tasks/{b}", headers=H).json()["state"] == "cancelled"
    assert client.post(f"/tasks/{a}/cancel", headers=H).json()["state"] == "cancelled"


# ---------- agents and approvals ----------
def test_agent_lifecycle(client):
    sid = _session(client)
    agent = client.post(f"/sessions/{sid}/agents", headers=H, json={"role": "architect", "label": "A1"}).json()
    assert agent["state"] == "spawned"
    assert client.post(f"/agents/{agent['id']}/heartbeat", headers=H).status_code == 200
    tid = _task(client, sid).json()["task"]["id"]
    busy = client.patch(f"/agents/{agent['id']}", headers=H, json={"state": "busy", "current_task_id": tid}).json()
    assert busy["state"] == "busy" and busy["current_task_id"] == tid
    done = client.patch(f"/agents/{agent['id']}", headers=H, json={"state": "done"}).json()
    assert done["finished_at"]


def test_approvals(client):
    sid = _session(client)
    tid = _task(client, sid).json()["task"]["id"]
    req = client.post(f"/sessions/{sid}/approvals", headers=H,
                      json={"kind": "merge", "task_id": tid, "payload": {"diff": "+x"}})
    assert req.status_code == 201
    aid = req.json()["id"]
    pending = client.get(f"/sessions/{sid}/approvals?state=pending", headers=H).json()["approvals"]
    assert [a["id"] for a in pending] == [aid]
    decided = client.post(f"/approvals/{aid}/decide", headers=H, json={"approved": True, "by": "sid"}).json()
    assert decided["state"] == "approved" and decided["decided_by"] == "sid"
    assert client.post(f"/approvals/{aid}/decide", headers=H,
                       json={"approved": False, "by": "sid"}).status_code == 409


# ---------- events ----------
def test_events_replay_is_ordered_and_filtered(client):
    sid = _session(client)
    tid = _task(client, sid).json()["task"]["id"]
    claimed = _claim(client, sid).json()["task"]
    client.post(f"/tasks/{tid}/complete", headers=H, json={"token": claimed["claim_token"]})
    events = _events(client, sid)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert {"session.created", "task.created", "task.claimed", "task.done"} <= {e["type"] for e in events}
    tail = _events(client, sid, after=events[-1]["seq"])
    assert tail == []


def test_event_sequence_is_per_session(client):
    s1, s2 = _session(client), _session(client)
    _task(client, s1)
    _task(client, s1)
    _task(client, s2)
    assert [e["seq"] for e in _events(client, s1)] == [1, 2, 3]
    assert [e["seq"] for e in _events(client, s2)] == [1, 2]


def test_secrets_are_scrubbed_before_events_and_results_are_stored(client):
    sid = _session(client)
    tid = _task(client, sid).json()["task"]["id"]
    claimed = _claim(client, sid).json()["task"]
    result = {"api_key": "abc123", "note": "login ibssh_deadbeef and run",
              "auth": "Bearer abcdefghijklmnop", "token_count": 3}
    client.post(f"/tasks/{tid}/complete", headers=H, json={"token": claimed["claim_token"], "result": result})
    task = client.get(f"/tasks/{tid}", headers=H).json()
    assert task["result"]["api_key"] == "[redacted]"
    assert "ibssh_" not in json.dumps(task["result"])
    assert task["result"]["auth"] == "Bearer [redacted]"
    done = [e for e in _events(client, sid) if e["type"] == "task.done"][0]
    assert "ibssh_" not in json.dumps(done) and "abcdefghijkl" not in json.dumps(done)


def test_task_text_fields_are_scrubbed(client):
    sid = _session(client)
    tid = _task(client, sid, objective="use ibssh_deadbeefcafe now").json()["task"]["id"]
    assert "ibssh_" not in client.get(f"/tasks/{tid}", headers=H).json()["objective"]
    claimed = _claim(client, sid).json()["task"]
    r = client.post(f"/tasks/{tid}/fail", headers=H,
                    json={"token": claimed["claim_token"], "error": "sk-abcdefghijklmnop leaked"})
    assert "sk-abc" not in r.json()["error"]


def test_scrub_walks_nested_values():
    out = eng.scrub({"nested": [{"password": "p"}, {"note": "key sk-abcdefghijklmnop"}]})
    assert out["nested"][0]["password"] == "[redacted]"
    assert "sk-abc" not in json.dumps(out)


def test_restart_interrupts_inflight_and_never_reruns(client):
    sid = _session(client)
    tid = _task(client, sid).json()["task"]["id"]
    _claim(client, sid)
    assert eng.interrupt_inflight() >= 1
    assert client.get(f"/tasks/{tid}", headers=H).json()["state"] == "interrupted"
    assert any(e["type"] == "task.interrupted" for e in _events(client, sid))
    assert _claim(client, sid).json()["task"] is None


# ---------- live event stream ----------
def _collect(gen):
    async def run():
        return [line async for line in gen]
    return asyncio.run(run())


def test_sse_replays_existing_events(client):
    sid = _session(client)
    _task(client, sid)
    lines = _collect(eng.event_lines(sid, 0, poll=0.01, max_seconds=0.1))
    assert any("id: 1" in line and "event: session.created" in line for line in lines)
    assert any("event: task.created" in line for line in lines)


def test_sse_streams_a_new_event_while_open(client):
    sid = _session(client)

    async def scenario():
        lines = []

        async def consume():
            async for line in eng.event_lines(sid, 0, poll=0.01, max_seconds=5):
                lines.append(line)
                if "event: task.created" in line:
                    return
        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0.1)
        _task(client, sid, objective="appears live")
        await asyncio.wait_for(consumer, timeout=5)
        return lines

    lines = asyncio.run(scenario())
    assert any("event: task.created" in line and "appears live" in line for line in lines)


def _start_server():
    port = socket.socket()
    port.bind(("127.0.0.1", 0))
    chosen = port.getsockname()[1]
    port.close()
    server = uvicorn.Server(uvicorn.Config(eng.app, host="127.0.0.1", port=chosen, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    return server, f"http://127.0.0.1:{chosen}"


WORKER = r'''
import json, os, urllib.request
req = urllib.request.Request(os.environ["BASE"] + "/sessions/%s/tasks/claim" % os.environ["SID"],
    data=b"{}", method="POST",
    headers={"Authorization": "Bearer " + os.environ["TOKEN"], "Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=30) as r:
    task = json.load(r)["task"]
print("WIN" if task else "LOSE")
'''


def test_claim_is_atomic_across_processes(client):
    sid = _session(client, "multi-process claim")
    tid = _task(client, sid).json()["task"]["id"]
    server, base = _start_server()
    try:
        env = {**os.environ, "BASE": base, "SID": str(sid), "TOKEN": "eng-test-token"}
        procs = [subprocess.Popen([sys.executable, "-c", WORKER], env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) for _ in range(4)]
        outs = [p.communicate(timeout=60) for p in procs]
    finally:
        server.should_exit = True
    winners = [out.strip() for out, _ in outs if out.strip() == "WIN"]
    assert len(winners) == 1, outs
    task = client.get(f"/tasks/{tid}", headers=H).json()
    assert task["state"] == "claimed" and task["attempts"] == 1


CHILD = r'''
import json, os, subprocess, urllib.request
base, sid, tid = os.environ["BASE"], int(os.environ["SID"]), int(os.environ["TID"])

def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
        headers={"Authorization": "Bearer " + os.environ["TOKEN"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)

claimed = call("POST", "/sessions/%d/tasks/claim" % sid, {"agent": "git-subprocess"})["task"]
assert claimed and claimed["id"] == tid, claimed
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=os.environ["REPO"], text=True).strip()
call("POST", "/tasks/%d/heartbeat" % tid, {"token": claimed["claim_token"], "lease_s": 30})
call("POST", "/tasks/%d/complete" % tid, {"token": claimed["claim_token"], "result": {"commit": sha}})
print(sha)
'''


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_live_event_from_a_subprocess_inside_a_git_repo(client, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(("git", *args), cwd=repo, check=True, capture_output=True, text=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "baseline.txt").write_text("v1\n")
    git("add", "baseline.txt")
    git("commit", "-m", "baseline")
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    sid = _session(client, "subprocess session")
    tid = _task(client, sid, objective="inspect baseline").json()["task"]["id"]
    server, base = _start_server()
    try:
        async def scenario():
            lines = []

            async def consume():
                async for line in eng.event_lines(sid, 0, poll=0.02, max_seconds=20):
                    lines.append(line)
                    if "event: task.done" in line:
                        return
            consumer = asyncio.create_task(consume())
            await asyncio.sleep(0.2)
            env = {**os.environ, "BASE": base, "SID": str(sid), "TID": str(tid),
                   "TOKEN": "eng-test-token", "REPO": str(repo)}
            out = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", CHILD], env=env,
                                          capture_output=True, text=True, timeout=60)
            assert out.returncode == 0, out.stderr + out.stdout
            await asyncio.wait_for(consumer, timeout=25)
            return lines, out.stdout.strip()

        lines, child_sha = asyncio.run(scenario())
    finally:
        server.should_exit = True

    assert child_sha == sha
    assert any("event: task.claimed" in line for line in lines)
    assert any("event: task.done" in line and sha in line for line in lines)
    task = client.get(f"/tasks/{tid}", headers=H).json()
    assert task["state"] == "done" and task["result"] == {"commit": sha}
    assert [e["seq"] for e in _events(client, sid)] == list(range(1, len(_events(client, sid)) + 1))
