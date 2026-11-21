"""Task 13: per-worker and session diffs, digests, and diff routes."""
from __future__ import annotations

import contextlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

import app as eng
import bridge_client
import diffs
import executions
import m2_schema
import streaming

H = {"Authorization": "Bearer eng-test-token"}


@pytest.fixture(scope="module")
def client():
    with TestClient(eng.app) as c:
        yield c


@pytest.fixture()
def db(tmp_path):
    conn = sqlite3.connect(tmp_path / "eng.db", isolation_level=None, check_same_thread=False)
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


def _session(client, title="diff session"):
    r = client.post("/sessions", headers=H, json={"title": title, "repo": "demo", "base_branch": "main"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _task(client, sid, objective="do the work"):
    r = client.post(f"/sessions/{sid}/tasks", headers=H, json={"objective": objective})
    assert r.status_code == 201, r.text
    return r.json()["task"]["id"]


def _execute(client, tid):
    r = client.post(f"/tasks/{tid}/execute", headers=H)
    assert r.status_code == 201, r.text
    return r.json()


def _file(path, status="M", additions=1, deletions=0, binary=False, old_path=None):
    record = {"path": path, "status": status, "staged": False, "unstaged": True,
              "additions": additions, "deletions": deletions, "binary": binary, "blob": None}
    if old_path:
        record["old_path"] = old_path
    return record


def _view(head="head-1", files=None, untracked=None):
    files = files or []
    return {"job_id": "unused", "stale": False, "base": "base-1", "head": head, "branch": "eng/x",
            "ahead": 0, "staged": [], "unstaged": [f["path"] for f in files], "untracked": untracked or [],
            "files": files, "commits": [], "digest": "bridge-digest", "dropped_unsafe_paths": 0}


class StubBridge:
    def __init__(self, views):
        self.views = views
        self.calls = []

    def diff(self, job_id, include_untracked=False):
        self.calls.append((job_id, include_untracked))
        value = self.views[job_id]
        if isinstance(value, Exception):
            raise value
        return dict(value)


# ---------- digest ----------
def test_digest_is_order_insensitive_and_content_sensitive():
    a = _view(files=[_file("b.py", additions=1), _file("a.py", additions=2)], untracked=["n.txt"])
    b = _view(files=[_file("a.py", additions=2), _file("b.py", additions=1)], untracked=["n.txt"])
    changed = _view(files=[_file("a.py", additions=3), _file("b.py", additions=1)], untracked=["n.txt"])
    extra_untracked = _view(files=[_file("a.py", additions=2), _file("b.py", additions=1)],
                            untracked=["n.txt", "m.txt"])
    assert diffs.digest(a) == diffs.digest(b)
    assert diffs.digest(a) != diffs.digest(changed)
    assert diffs.digest(a) != diffs.digest(extra_untracked)
    assert diffs.digest(_view(head="head-2")) != diffs.digest(_view(head="head-1"))


# ---------- routes ----------
def test_execute_route_is_atomic_and_idempotent_never(client):
    sid = _session(client)
    tid = _task(client, sid)
    body = _execute(client, tid)
    ex, task = body["execution"], body["task"]
    assert ex["state"] == "queued" and ex["job_id"] == bridge_client.job_id_for(tid, 1)
    assert task["state"] == "running" and task["execution_id"] == ex["id"]
    assert task["review_state"] == "none" and "claim_token" not in task
    assert client.post(f"/tasks/{tid}/execute", headers=H).status_code == 409


def test_execute_requires_ready_and_open_session(client):
    sid = _session(client)
    first = _task(client, sid, "first")
    second = _task(client, sid, "second")
    client.post(f"/tasks/{second}/deps", headers=H, json={"depends_on": [first]})
    assert client.post(f"/tasks/{second}/execute", headers=H).status_code == 409
    other = _session(client)
    client.post(f"/sessions/{other}/cancel", headers=H)
    late = client.post(f"/sessions/{other}/tasks", headers=H, json={"objective": "late"})
    assert late.status_code == 409


def test_execution_diff_route_requires_auth_and_attributes(client, monkeypatch):
    sid = _session(client)
    tid = _task(client, sid)
    ex = _execute(client, tid)["execution"]
    stub = StubBridge({ex["job_id"]: _view(files=[_file("src/a.py")])})
    monkeypatch.setattr(eng, "_bridge", stub)

    assert client.get(f"/executions/{ex['id']}/diff").status_code == 401
    r = client.get(f"/executions/{ex['id']}/diff", headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["execution_id"] == ex["id"] and body["task_id"] == tid
    assert body["worker"] == ex["job_id"] and body["files"][0]["path"] == "src/a.py"
    client.get(f"/executions/{ex['id']}/diff?include_untracked=1", headers=H)
    assert stub.calls[-1] == (ex["job_id"], True)


def test_unknown_execution_and_unknown_session_are_404(client, monkeypatch):
    monkeypatch.setattr(eng, "_bridge", StubBridge({}))
    assert client.get("/executions/999999/diff", headers=H).status_code == 404
    assert client.get("/sessions/999999/diff", headers=H).status_code == 404


def test_diff_routes_report_unconfigured_bridge_as_503(client, monkeypatch):
    sid = _session(client)
    tid = _task(client, sid)
    ex = _execute(client, tid)["execution"]
    monkeypatch.setattr(eng, "_bridge", None)
    assert client.get(f"/executions/{ex['id']}/diff", headers=H).status_code == 503
    assert client.get(f"/sessions/{sid}/diff", headers=H).status_code == 503


def test_bridge_conflicts_pass_through_as_409(client, monkeypatch):
    sid = _session(client)
    tid = _task(client, sid)
    ex = _execute(client, tid)["execution"]
    for detail in ("index_locked", "workspace_unavailable"):
        monkeypatch.setattr(eng, "_bridge",
                            StubBridge({ex["job_id"]: bridge_client.BridgeConflict(409, detail)}))
        r = client.get(f"/executions/{ex['id']}/diff", headers=H)
        assert r.status_code == 409 and r.json()["detail"] == detail


def test_session_diff_flags_conflicts_and_keeps_git_facts(client, monkeypatch):
    sid = _session(client)
    task_a = _task(client, sid, "a")
    task_b = _task(client, sid, "b")
    ex_a = _execute(client, task_a)["execution"]
    ex_b = _execute(client, task_b)["execution"]
    view_a = _view("head-a", [_file("src/app.py", additions=2),
                              _file("old.py", status="D", additions=0, deletions=4),
                              _file("img.png", binary=True),
                              _file("new.py", status="R", old_path="was.py")],
                   untracked=["notes.txt"])
    view_b = _view("head-b", [_file("src/app.py", additions=5),
                              _file("only-b.txt", status="A", additions=1)])
    monkeypatch.setattr(eng, "_bridge", StubBridge({ex_a["job_id"]: view_a, ex_b["job_id"]: view_b}))

    r = client.get(f"/sessions/{sid}/diff?include_untracked=1", headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [w["worker"] for w in body["workers"]] == [ex_a["job_id"], ex_b["job_id"]]
    assert body["combined"]["conflicts"] == ["src/app.py"]
    hits = body["combined"]["files_by_path"]["src/app.py"]
    assert [h["worker"] for h in hits] == [ex_a["job_id"], ex_b["job_id"]]
    assert body["combined"]["files_by_path"]["notes.txt"][0]["status"] == "U"

    worker_a = body["workers"][0]
    by_path = {f["path"]: f for f in worker_a["files"]}
    assert by_path["img.png"]["binary"] is True
    assert by_path["old.py"]["status"] == "D" and by_path["old.py"]["deletions"] == 4
    assert by_path["new.py"]["old_path"] == "was.py" and by_path["new.py"]["status"] == "R"


def test_session_diff_survives_one_unavailable_workspace(client, monkeypatch):
    sid = _session(client)
    ex_a = _execute(client, _task(client, sid, "a"))["execution"]
    ex_b = _execute(client, _task(client, sid, "b"))["execution"]
    stub = StubBridge({ex_a["job_id"]: _view(files=[_file("a.py")]),
                       ex_b["job_id"]: bridge_client.BridgeConflict(409, "workspace_unavailable")})
    monkeypatch.setattr(eng, "_bridge", stub)
    r = client.get(f"/sessions/{sid}/diff", headers=H)
    assert r.status_code == 200, r.text
    by_worker = {w["worker"]: w for w in r.json()["workers"]}
    assert by_worker[ex_b["job_id"]]["error"] == "workspace_unavailable"
    assert r.json()["combined"]["conflicts"] == []


# ---------- live diff events ----------
def _session_row(c):
    ts = eng.now_iso()
    return c.execute("INSERT INTO sessions (title, repo, base_branch, created_at, updated_at)"
                     " VALUES ('s','demo','main',?,?)", (ts, ts)).lastrowid


def _task_row(c, sid):
    ts = eng.now_iso()
    return c.execute("INSERT INTO tasks (session_id, objective, created_at, updated_at)"
                     " VALUES (?,?,?,?)", (sid, "work", ts, ts)).lastrowid


class PollBridge:
    def __init__(self):
        self.diff_view = _view()
        self.status_calls = 0

    def submit(self, spec):
        return {"state": "queued"}

    def status(self, job_id):
        self.status_calls += 1
        return {"state": "running"}

    def logs(self, job_id, stdout_after=0, stderr_after=0, limit=65536):
        return {"stdout": {"data_b64": "", "next": stdout_after, "size": stdout_after, "eof": True},
                "stderr": {"data_b64": "", "next": stderr_after, "size": stderr_after, "eof": True}}

    def diff(self, job_id, include_untracked=False):
        return dict(self.diff_view)


def test_live_diff_event_is_emitted_only_when_the_digest_changes(db):
    sid = _session_row(db)
    tid = _task_row(db, sid)
    with locked(db):
        ex = dict(executions.start_execution(db, tid))
    bridge = PollBridge()
    clock = {"t": 100.0}
    poller = streaming.Poller(bridge, interval=0.0, diff_interval=5.0,
                              read=lambda: contextlib.nullcontext(db), tx=lambda: locked(db),
                              now=lambda: clock["t"])

    poller.poll_once()  # submit
    clock["t"] += 1
    poller.poll_once()  # first status: running, diff baseline only
    assert not [e for e in _events(db, sid) if e["type"] == "diff.updated"]

    clock["t"] += 5
    bridge.diff_view = _view("head-2", [_file("a.py", additions=3)])
    poller.poll_once()
    updates = [e for e in _events(db, sid) if e["type"] == "diff.updated"]
    assert len(updates) == 1
    assert updates[0]["payload"]["digest"] == diffs.digest(bridge.diff_view)
    assert updates[0]["payload"]["execution_id"] == ex["id"]

    clock["t"] += 5
    poller.poll_once()  # unchanged payload
    assert len([e for e in _events(db, sid) if e["type"] == "diff.updated"]) == 1


def _events(c, sid):
    return [dict(r, payload=eng.json.loads(r["payload"]))
            for r in c.execute("SELECT * FROM events WHERE session_id=? ORDER BY seq", (sid,))]
