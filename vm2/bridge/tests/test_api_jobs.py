"""/jobs API: auth, idempotent submit, validation, lifecycle through the real scheduler with a scripted dsh-ctl,
log streaming, artifacts, verify, and legacy regressions (routes, health shape, slot sharing)."""
import base64
import hashlib
import shutil
import time

import pytest

import app as bridge_app
import store
from tests.test_jobs import EXITED_OK, ScriptedCtl

H = {"Authorization": "Bearer test-token"}
_next = iter(range(1000, 10**6))


@pytest.fixture
def env(client, bridge_root, monkeypatch):
    """A clean engineering state with dsh-ctl replaced by the scripted double (the session DB is shared)."""
    c = store.connect(bridge_app.DB_PATH)
    c.execute("DELETE FROM tasks WHERE kind='engineering'")
    c.execute("DELETE FROM workspaces")
    c.close()
    for d in ("inbox", "workspaces", "snapshots", "jobs"):
        for p in (bridge_root / d).glob("eng-*"):
            shutil.rmtree(p, ignore_errors=True)
    ctl = ScriptedCtl(bridge_root)
    monkeypatch.setattr(bridge_app, "ctl", ctl)
    return client, ctl, bridge_root


def body(**kw):
    n = next(_next)
    return {"task_id": n, "attempt": 1, "session_id": 1, "repo_key": "atlas", "base_branch": "main",
            "branch": f"atlas/1/w{n}", "prompt": "make the change", "timeout_s": 600, **kw}


def test_every_jobs_route_needs_the_token(env):
    client, _, _ = env
    j = "eng-0123456789abcdef"
    for method, path in (("post", "/jobs"), ("get", f"/jobs/{j}"), ("post", f"/jobs/{j}/cancel"),
                         ("get", f"/jobs/{j}/logs"), ("get", f"/jobs/{j}/verify"), ("get", f"/jobs/{j}/artifacts"),
                         ("get", f"/jobs/{j}/artifacts/patch")):
        assert getattr(client, method)(path).status_code == 401, path


def test_submit_is_idempotent_201_then_200(env):
    client, _, _ = env
    b = body()
    r1 = client.post("/jobs", headers=H, json=b)
    assert r1.status_code == 201, r1.text
    v1 = r1.json()
    assert v1["state"] == "queued" and v1["duplicate"] is False and v1["job_id"].startswith("eng-")
    r2 = client.post("/jobs", headers=H, json=b)
    assert r2.status_code == 200 and r2.json()["duplicate"] is True and r2.json()["job_id"] == v1["job_id"]


@pytest.mark.parametrize("patch", [
    {"branch": "../evil"}, {"base_branch": "-rf"}, {"repo_key": "Bad Key"}, {"base_commit": "zzzz"},
    {"timeout_s": 5}, {"timeout_s": 99999}, {"prompt": "x"}, {"attempt": 0},
    {"input_files": {"a.txt": "x"}}, {"branch": "a/b.lock"},
])
def test_invalid_submissions_are_422_and_create_nothing(env, patch):
    client, ctl, _ = env
    assert client.post("/jobs", headers=H, json=body(**patch)).status_code == 422
    c = store.connect(bridge_app.DB_PATH)
    assert c.execute("SELECT COUNT(*) FROM tasks WHERE kind='engineering'").fetchone()[0] == 0 and ctl.calls == []


def test_workspace_collision_is_409(env):
    client, _, root = env
    b = body()
    import jobs
    (root / "workspaces" / jobs.job_id_for(b["task_id"], b["attempt"])).mkdir()
    assert client.post("/jobs", headers=H, json=b).status_code == 409


def test_get_unknown_malformed_and_legacy_ids_are_404(env):
    client, _, _ = env
    for jid in ("eng-ffffffffffffffff", "not-a-job", "task-aaaaaaaaaaaa", "eng-%2e%2e"):
        assert client.get(f"/jobs/{jid}", headers=H).status_code == 404, jid


def test_full_lifecycle_through_the_api(env):
    client, ctl, root = env
    v = client.post("/jobs", headers=H, json=body()).json()
    job = v["job_id"]
    assert client.get(f"/jobs/{job}", headers=H).json()["queue_position"] == 1
    bridge_app.SCHED.tick_once()
    g = client.get(f"/jobs/{job}", headers=H).json()
    assert g["state"] == "running" and g["workspace"]["state"] == "active" and g["queue_position"] is None
    ctl.status[job] = dict(EXITED_OK)
    bridge_app.SCHED.tick_once()
    g = client.get(f"/jobs/{job}", headers=H).json()
    assert g["state"] == "completed" and g["exit_code"] == 0 and g["workspace"]["state"] == "retained"


def test_cancel_over_the_api_queued_and_running(env):
    client, ctl, _ = env
    q = client.post("/jobs", headers=H, json=body()).json()["job_id"]
    assert client.post(f"/jobs/{q}/cancel", headers=H).json()["state"] == "cancelled"
    r = client.post("/jobs", headers=H, json=body()).json()["job_id"]
    bridge_app.SCHED.tick_once()
    assert client.post(f"/jobs/{r}/cancel", headers=H).json()["state"] == "cancelled"
    assert client.post(f"/jobs/{r}/cancel", headers=H).json()["state"] == "cancelled"   # idempotent
    assert client.post("/jobs/eng-ffffffffffffffff/cancel", headers=H).status_code == 404


def test_log_streaming_with_offsets_and_redaction(env):
    client, _, root = env
    job = client.post("/jobs", headers=H, json=body()).json()["job_id"]
    (root / "jobs" / job).mkdir(parents=True)
    (root / "jobs" / job / "stdout.log").write_bytes(b"step 1\nAuthorization: Bearer abcdefghijklmnop1234\nstep 2\n")
    (root / "jobs" / job / "stderr.log").write_bytes(b"warn\n")
    r = client.get(f"/jobs/{job}/logs", headers=H).json()
    out = base64.b64decode(r["stdout"]["data_b64"])
    assert b"step 1" in out and b"Bearer [redacted]" in out and b"abcdefghijklmnop1234" not in out
    assert base64.b64decode(r["stderr"]["data_b64"]) == b"warn\n" and r["stdout"]["eof"] and r["stderr"]["eof"]
    with open(root / "jobs" / job / "stdout.log", "ab") as f:                      # the job keeps writing
        f.write(b"step 3\n")
    r2 = client.get(f"/jobs/{job}/logs?stdout_after={r['stdout']['next']}&stderr_after={r['stderr']['next']}", headers=H).json()
    assert base64.b64decode(r2["stdout"]["data_b64"]) == b"step 3\n" and base64.b64decode(r2["stderr"]["data_b64"]) == b""
    assert client.get(f"/jobs/{job}/logs?limit=0", headers=H).status_code == 422
    assert client.get(f"/jobs/{job}/logs?stdout_after=-1", headers=H).status_code == 422


def test_artifacts_list_hash_and_download(env):
    client, _, root = env
    job = client.post("/jobs", headers=H, json=body()).json()["job_id"]
    assert client.get(f"/jobs/{job}/artifacts", headers=H).json()["artifacts"] == []
    snap = root / "snapshots" / job
    snap.mkdir(parents=True)
    patch = b"diff --git a/x b/x\n+hello\n"
    (snap / "changes.diff").write_bytes(patch)
    (snap / "manifest.json").write_bytes(b'{"job": "x"}')
    rows = {a["kind"]: a for a in client.get(f"/jobs/{job}/artifacts", headers=H).json()["artifacts"]}
    assert set(rows) == {"patch", "manifest"} and rows["patch"]["sha256"] == hashlib.sha256(patch).hexdigest()
    dl = client.get(f"/jobs/{job}/artifacts/patch", headers=H)
    assert dl.status_code == 200 and dl.content == patch and dl.headers["x-content-sha256"] == rows["patch"]["sha256"]
    assert client.get(f"/jobs/{job}/artifacts/untracked", headers=H).status_code == 404   # not produced
    assert client.get(f"/jobs/{job}/artifacts/../../etc/passwd", headers=H).status_code == 404
    assert client.get(f"/jobs/{job}/artifacts/stdout", headers=H).status_code == 404       # logs only via /logs (redacted)


def test_verify_delegates_to_dsh_ctl(env):
    client, ctl, _ = env
    job = client.post("/jobs", headers=H, json=body()).json()["job_id"]
    r = client.get(f"/jobs/{job}/verify", headers=H).json()
    assert r["ok"] is True and r["exit_code"] == 0 and ("workspace-verify", job) in ctl.calls


def test_legacy_routes_and_health_shape_are_unchanged(env):
    client, _, _ = env
    r = client.post("/tasks", headers=H, json={"objective": "legacy smoke test", "timeout_s": 60})
    assert r.status_code == 201 and r.json()["status"] == "queued" and r.json()["task_id"].startswith("task-")
    tid = r.json()["task_id"]
    assert client.get(f"/tasks/{tid}", headers=H).json()["status"] == "queued"
    assert client.get("/tasks/task-ffffffffffff", headers=H).status_code == 404
    eng = client.post("/jobs", headers=H, json=body()).json()["job_id"]
    assert client.get(f"/tasks/{eng}", headers=H).status_code == 404            # engineering jobs are not legacy tasks
    h = client.get("/health").json()
    assert {"bridge", "ollama", "freellmapi", "dsh", "tasks"} <= set(h) and {"slots", "running_by_kind"} <= set(h)
    assert "engineering" not in str(h["tasks"]) and h["slots"]["limit"] == 2
    store.transition(store.connect(bridge_app.DB_PATH), tid, "queued", "cancelled")


def test_legacy_worker_waits_while_engineering_holds_both_slots(env):
    client, ctl, _ = env
    c = store.connect(bridge_app.DB_PATH)
    c.execute("UPDATE tasks SET status='cancelled' WHERE kind='legacy' AND status='queued'")
    e1 = client.post("/jobs", headers=H, json=body()).json()["job_id"]
    e2 = client.post("/jobs", headers=H, json=body()).json()["job_id"]
    for e, t in ((e1, 1.0), (e2, 2.0)):
        store.update_fields(c, e, created_at=time.time() - 100 + t)
    bridge_app.SCHED.tick_once()
    bridge_app.SCHED.tick_once()
    assert {client.get(f"/jobs/{e}", headers=H).json()["state"] for e in (e1, e2)} == {"running"}
    legacy = client.post("/tasks", headers=H, json={"objective": "legacy waits", "timeout_s": 60}).json()["task_id"]
    assert bridge_app.legacy_step(c) is None                                     # both slots busy: wait
    assert c.execute("SELECT status FROM tasks WHERE task_id=?", (legacy,)).fetchone()[0] == "queued"
    ctl.status[e1] = dict(EXITED_OK)
    bridge_app.SCHED.tick_once()
    row = bridge_app.legacy_step(c)
    assert row is not None and row["task_id"] == legacy                           # a slot freed: the legacy job starts
    store.transition(c, legacy, "starting", "cancelled")


def test_an_engineering_job_at_the_queue_head_blocks_the_legacy_worker(env):
    client, _, _ = env
    c = store.connect(bridge_app.DB_PATH)
    c.execute("UPDATE tasks SET status='cancelled' WHERE kind='legacy' AND status='queued'")
    eng = client.post("/jobs", headers=H, json=body()).json()["job_id"]
    store.update_fields(c, eng, created_at=1.0)                                   # older than any legacy job
    legacy = client.post("/tasks", headers=H, json={"objective": "legacy behind", "timeout_s": 60}).json()["task_id"]
    assert bridge_app.legacy_step(c) is None                                      # FIFO: no skipping ahead of the head
    store.transition(c, legacy, "queued", "cancelled")
