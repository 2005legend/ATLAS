"""Engineering scheduler: shared two-slot FIFO, lifecycle mapping, cancel, reconciliation (scripted dsh-ctl)."""
import json
import shutil
import subprocess
import time

import pytest

import jobs
import store
from tests.test_store import legacy_db

RUNNING = {"loaded": True, "active_state": "active", "sub_state": "running", "result": "success", "exit_code": None}
EXITED_OK = {"loaded": True, "active_state": "active", "sub_state": "exited", "result": "success", "exit_code": 0}
FAILED7 = {"loaded": True, "active_state": "failed", "sub_state": "failed", "result": "exit-code", "exit_code": 7}
TIMEOUT = {"loaded": True, "active_state": "failed", "sub_state": "failed", "result": "timeout", "exit_code": None}
GONE = {"loaded": False, "active_state": "inactive", "sub_state": "dead", "result": "", "exit_code": None}


def cp(rc, data):
    return subprocess.CompletedProcess(["dsh-ctl"], rc, json.dumps(data) + "\n", "")


class ScriptedCtl:
    """A dsh-ctl double: real-looking JSON, scripted unit states, hooks and failures per subcommand."""

    def __init__(self, root):
        self.root, self.calls, self.status, self.hooks, self.fail = root, [], {}, {}, {}
        self.out, self.seq, self.raises = {}, {}, {}   # canned (rc, stdout) per op; ordered replies; exceptions

    def ops(self, op=None, job=None):
        return [c for c in self.calls if (op is None or c[0] == op) and (job is None or c[1] == job)]

    def __call__(self, *args, text=True, **kw):
        self.calls.append(args)
        op, job = args[0], args[1] if len(args) > 1 else None
        if op in self.hooks:
            self.hooks[op](job)
        if op in self.raises:
            raise self.raises[op]
        if self.seq.get(op):
            rc, so = self.seq[op].pop(0)
            return subprocess.CompletedProcess(["dsh-ctl", *args], rc, so, "" if isinstance(so, str) else b"")
        if op in self.out:
            rc, so = self.out[op]
            return subprocess.CompletedProcess(["dsh-ctl", *args], rc, so, "" if isinstance(so, str) else b"")
        if op in self.fail:
            return cp(*self.fail[op])
        ws = self.root / "workspaces" / str(job)
        if op == "workspace-create":
            ws.mkdir()
            return cp(0, {"ok": True, "job": job, "repo_key": "atlas", "repo_url": "/srv/x", "base_branch": "main",
                          "base_commit_requested": None, "base_commit_resolved": "a" * 40, "branch": f"b/{job}",
                          "path": str(ws)})
        if op == "workspace-verify":
            return cp(0, {"ok": True, "branch": f"b/{job}", "base": "a" * 40, "errors": []})
        if op == "start":
            self.status[job] = dict(RUNNING)
            return cp(0, {"ok": True, "job": job, "unit": f"dsh-{job}.service"})
        if op == "status":
            return cp(0, self.status.get(job, GONE))
        if op == "stop":
            self.status[job] = dict(GONE)
            return cp(0, {"job": job, "stopped": True, "active_state": "inactive"})
        if op == "snapshot":
            return cp(0, {"ok": True, "path": str(self.root / "snapshots" / str(job)), "diff_bytes": 3,
                          "untracked_files": 0, "snapshot_at": time.time()})
        return cp(0, {})


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "dsh"
    for d in ("inbox", "workspaces", "snapshots", "jobs"):
        (root / d).mkdir(parents=True)
    db = legacy_db(root / "tasks.db")
    c = store.connect(db)
    store.init_schema(c)
    c.close()
    ctl = ScriptedCtl(root)
    return root, db, ctl, jobs.Scheduler(root, db, ctl)


def spec(i, **kw):
    return {"task_id": i, "attempt": 1, "session_id": 1, "repo_key": "atlas", "base_branch": "main",
            "base_commit": None, "branch": f"atlas/1/w{i}", "prompt": "do the work", "timeout_s": 600, **kw}


def submit(sch, db, i, created):
    v = sch.submit(spec(i))
    c = store.connect(db)
    store.update_fields(c, v["job_id"], created_at=created)
    c.close()
    return v["job_id"]


def legacy_job(db, job_id, created, status="queued"):
    c = store.connect(db)
    store.create_job(c, {"task_id": job_id, "objective": "legacy", "allowed_tools": "[]", "timeout_s": 60,
                         "workspace_id": job_id, "status": status, "created_at": created, "kind": "legacy"})
    c.close()


def state(sch, job):
    return sch.job_view(job)["state"]


def test_submit_is_idempotent_and_refuses_collisions(env):
    root, db, ctl, sch = env
    v1 = sch.submit(spec(1))
    assert v1["state"] == "queued" and v1["duplicate"] is False and v1["job_id"] == jobs.job_id_for(1, 1)
    assert (root / "inbox" / v1["job_id"] / "workspace.json").is_file()
    assert "Commit your work" in (root / "inbox" / v1["job_id"] / "prompt.txt").read_text()
    v2 = sch.submit(spec(1))
    assert v2["duplicate"] is True and v2["job_id"] == v1["job_id"]
    c = store.connect(db)
    assert c.execute("SELECT COUNT(*) FROM tasks WHERE kind='engineering'").fetchone()[0] == 1
    (root / "workspaces" / jobs.job_id_for(2, 1)).mkdir()
    with pytest.raises(jobs.JobError) as e:
        sch.submit(spec(2))
    assert e.value.status == 409 and c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2  # legacy seed + job 1


def test_fifo_across_kinds_and_two_slot_cap(env):
    root, db, ctl, sch = env
    legacy_job(db, "task-000000000001", created=1.0)
    e1, e2, e3 = (submit(sch, db, i, 10.0 + i) for i in (1, 2, 3))
    sch.tick_once()
    assert state(sch, e1) == "queued"          # the legacy job is older: the scheduler must not skip ahead
    c = store.connect(db)
    assert store.claim_slot(c, "task-000000000001")                  # the legacy worker takes it
    store.transition(c, "task-000000000001", "starting", "completed")
    sch.tick_once()
    sch.tick_once()
    assert state(sch, e1) == "running" and state(sch, e2) == "running" and state(sch, e3) == "queued"
    sch.tick_once()
    assert state(sch, e3) == "queued" and store.active_count(c) == 2   # cap holds
    ctl.status[e1] = dict(EXITED_OK)
    sch.tick_once()                             # finishing e1 frees a slot within the same tick
    assert state(sch, e1) == "completed" and state(sch, e3) == "running"
    assert [x[1] for x in ctl.ops("workspace-create")] == [e1, e2, e3]


def test_legacy_claim_refused_while_two_engineering_jobs_run(env):
    root, db, ctl, sch = env
    e1, e2 = submit(sch, db, 1, 1.0), submit(sch, db, 2, 2.0)
    sch.tick_once()
    sch.tick_once()
    legacy_job(db, "task-000000000002", created=3.0)
    c = store.connect(db)
    assert not store.claim_slot(c, "task-000000000002")
    ctl.status[e1] = dict(EXITED_OK)
    sch.tick_once()
    assert store.claim_slot(c, "task-000000000002")


def test_one_failure_does_not_touch_the_other_job(env):
    root, db, ctl, sch = env
    e1, e2 = submit(sch, db, 1, 1.0), submit(sch, db, 2, 2.0)
    sch.tick_once()
    sch.tick_once()
    ctl.status[e1] = dict(FAILED7)
    sch.tick_once()
    v = sch.job_view(e1)
    assert v["state"] == "failed" and v["exit_code"] == 7 and "exit-code" in v["error"]
    assert state(sch, e2) == "running" and ctl.ops("stop", e2) == [] and ctl.status[e2]["active_state"] == "active"
    assert v["workspace"]["state"] == "retained" and ctl.ops("snapshot", e1)


def test_completed_means_exit_zero_only(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    sch.tick_once()
    ctl.status[e1] = dict(EXITED_OK)
    sch.tick_once()
    v = sch.job_view(e1)
    assert v["state"] == "completed" and v["exit_code"] == 0 and "review" not in json.dumps(v)


def test_timeout_maps_to_timed_out(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    sch.tick_once()
    ctl.status[e1] = dict(TIMEOUT)
    sch.tick_once()
    v = sch.job_view(e1)
    assert v["state"] == "timed_out" and "600" in v["error"]


def test_vanished_unit_is_interrupted_not_completed(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    sch.tick_once()
    ctl.status[e1] = dict(GONE)
    sch.tick_once()
    assert state(sch, e1) == "interrupted"


def test_cancel_a_queued_job_never_touches_dsh_ctl(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    v = sch.cancel(e1)
    assert v["state"] == "cancelled" and ctl.calls == [] and not (root / "inbox" / e1).exists()
    sch.tick_once()
    assert ctl.calls == []                       # a cancelled job is never started


def test_cancel_during_starting_never_starts_the_unit(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    ctl.hooks["workspace-create"] = lambda job: sch.cancel(job)     # the request arrives mid-creation
    sch.tick_once()
    v = sch.job_view(e1)
    assert v["state"] == "cancelled" and ctl.ops("start") == [] and ctl.ops("snapshot", e1)
    assert v["workspace"]["state"] == "retained"


def test_cancel_running_stops_unit_then_records_cancelled(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    sch.tick_once()
    v = sch.cancel(e1)
    assert v["state"] == "cancelled" and ctl.ops("stop", e1) and v["workspace"]["state"] == "retained"
    c = store.connect(db)
    assert "job.cancelled" in [e["type"] for e in store.events(c, e1)]


def test_cancel_refused_by_systemd_keeps_the_job_running_and_says_so(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    sch.tick_once()
    ctl.fail["stop"] = (12, {"job": e1, "stopped": False, "active_state": "active"})
    v = sch.cancel(e1)
    assert v["state"] == "running" and v["cancel_requested"] and "still active" in v["error"]
    del ctl.fail["stop"]
    sch.tick_once()                              # a running job with a pending cancel is stopped again
    assert state(sch, e1) in ("running", "cancelled")
    sch.tick_once()
    assert state(sch, e1) == "cancelled"


def test_workspace_failure_fails_the_job_and_frees_the_slot(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    ctl.fail["workspace-create"] = (3, {"ok": False, "error": "repo_unavailable"})
    sch.tick_once()
    v = sch.job_view(e1)
    assert v["state"] == "failed" and "repo_unavailable" in v["error"] and ctl.ops("start") == []
    assert store.active_count(store.connect(db)) == 0 and not (root / "inbox" / e1).exists()


def test_snapshot_failure_never_changes_the_terminal_state(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    sch.tick_once()
    ctl.fail["snapshot"] = (6, {"ok": False, "error": "git_failure"})
    ctl.status[e1] = dict(EXITED_OK)
    sch.tick_once()
    v = sch.job_view(e1)
    assert v["state"] == "completed" and v["snapshot_error"] == "git_failure" and v["workspace"]["state"] == "retained"
    c = store.connect(db)
    assert "snapshot.failed" in [e["type"] for e in store.events(c, e1)]


def test_restart_reconciliation_stops_interrupts_and_never_reruns(env):
    root, db, ctl, sch = env
    e1, e2, e3 = (submit(sch, db, i, float(i)) for i in (1, 2, 3))
    sch.tick_once()
    sch.tick_once()
    c = store.connect(db)
    store.transition(c, e3, "queued", "starting")          # e3 was mid-start when the bridge died
    shutil.rmtree(root / "workspaces" / e2)                # e2's workspace vanished from disk
    before = len(ctl.ops("workspace-create")) + len(ctl.ops("start"))
    sch2 = jobs.Scheduler(root, db, ctl)                   # the "restarted" bridge
    summary = sch2.reconcile_startup()
    assert sorted(summary["interrupted"]) == sorted([e1, e2, e3]) and summary["zombies"] == []
    assert {state(sch2, j) for j in (e1, e2, e3)} == {"interrupted"}
    assert all(ctl.ops("stop", j) for j in (e1, e2, e3)) and ctl.ops("snapshot", e1)
    assert sch2.job_view(e2)["workspace"]["state"] == "missing" and sch2.job_view(e1)["workspace"]["state"] == "retained"
    sch2.tick_once()
    sch2.tick_once()
    assert len(ctl.ops("workspace-create")) + len(ctl.ops("start")) == before   # nothing was re-run


def test_unit_that_will_not_stop_is_surfaced_as_a_zombie_not_cancelled(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    sch.tick_once()
    ctl.fail["stop"] = (12, {"job": e1, "stopped": False, "active_state": "active"})
    sch2 = jobs.Scheduler(root, db, ctl)
    summary = sch2.reconcile_startup()
    v = sch2.job_view(e1)
    assert summary["zombies"] == [e1] and v["state"] == "running" and v["error"] == "zombie unit"
    assert sch2.health()["zombie_units"] == [e1]


def test_transient_status_failure_decides_nothing(env):
    root, db, ctl, sch = env
    e1 = submit(sch, db, 1, 1.0)
    sch.tick_once()
    ctl.fail["status"] = (1, {})                 # sudo hiccup: no verdict, no state change
    sch.tick_once()
    assert state(sch, e1) == "running"


def test_views_hide_legacy_jobs_and_health_is_additive(env):
    root, db, ctl, sch = env
    with pytest.raises(jobs.JobError) as e:
        sch.job_view("task-aaaaaaaaaaaa")
    assert e.value.status == 404
    submit(sch, db, 1, 1.0)
    sch.tick_once()
    h = sch.health()
    assert h["slots"] == {"limit": 2, "active": 1} and h["running_by_kind"] == {"engineering": 1}
