"""Engineering job scheduler for the DSH bridge.

One scheduler thread (tick_once is single-threaded and idempotent) promotes the globally oldest queued
engineering job into one of the two slots it SHARES with legacy jobs, through store.claim_slot, the only slot
authority. systemd is the process tracker: every tick asks `dsh-ctl status` for each running unit and maps
what it reports to a terminal state. Nothing is ever resubmitted automatically.

States: queued -> starting -> running -> completed | failed | timed_out | cancelled | interrupted.
`completed` means exit code 0 and nothing more.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

import store
import workspaces

TERMINAL = {"completed", "failed", "cancelled", "timed_out", "interrupted"}
ENG_TOOLS = '["exec","read","write"]'
SPEC_KEYS = ("repo_key", "base_branch", "base_commit", "branch")


class JobError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def job_id_for(task_id: str | int, attempt: int) -> str:
    return "eng-" + hashlib.sha256(f"{task_id}:{attempt}".encode()).hexdigest()[:16]


class Scheduler:
    def __init__(self, root: Path, db_path, ctl_fn: Callable, tick_s: float = 1.0, snapshot: bool = True):
        self.root, self.db_path, self.ctl, self.tick_s, self.snapshot = Path(root), db_path, ctl_fn, tick_s, snapshot
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.zombies: set[str] = set()

    # ---------- plumbing ----------
    @contextlib.contextmanager
    def _c(self):
        conn = store.connect(self.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="eng-scheduler")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception:  # never let a bad tick kill the scheduler
                pass
            self._stop.wait(self.tick_s)

    # ---------- submit / view ----------
    def submit(self, spec: dict) -> dict:
        for k in ("task_id", "attempt", "repo_key", "base_branch", "branch", "prompt", "timeout_s"):
            if spec.get(k) in (None, ""):
                raise JobError(422, f"missing {k}")
        job = job_id_for(spec["task_id"], spec["attempt"])
        key = f"eng:{spec['task_id']}:{spec['attempt']}"
        with self._c() as c:
            existing = store.by_idem(c, key)
            if existing is not None:
                return {**self._view(c, job), "duplicate": True}
            if workspaces.workspace_exists(self.root, job):
                raise JobError(409, "workspace_collision")
            ws_spec = {"repo_key": spec["repo_key"], "base_branch": spec["base_branch"],
                       "base_commit": spec.get("base_commit"), "branch": spec["branch"], "max_depth": 400}
            try:
                workspaces.write_inbox(self.root, job, ws_spec, spec["prompt"])
            except FileExistsError:
                raise JobError(409, "inbox_collision")
            meta = {k: spec.get(k) for k in (*SPEC_KEYS, "task_id", "attempt", "session_id")}
            try:
                store.create_job(c, {"task_id": job, "idempotency_key": key, "objective": spec["prompt"][:8000],
                                     "allowed_tools": ENG_TOOLS, "timeout_s": int(spec["timeout_s"]),
                                     "workspace_id": job, "status": "queued", "created_at": time.time(),
                                     "kind": "engineering", "workspace_key": job, "meta_json": json.dumps(meta)})
            except sqlite3.IntegrityError:  # lost a race on the same idempotency key
                workspaces.clean_inbox(self.root, job)
                return {**self._view(c, job), "duplicate": True}
            store.add_event(c, job, "job.queued", {"task_id": spec["task_id"], "attempt": spec["attempt"]})
            return {**self._view(c, job), "duplicate": False}

    def job_view(self, job_id: str) -> dict:
        with self._c() as c:
            return self._view(c, job_id)

    def _view(self, c: sqlite3.Connection, job_id: str) -> dict:
        row = store.get_job(c, job_id)
        if row is None or row["kind"] != "engineering":
            raise JobError(404, "job not found")
        ws = store.get_workspace(c, job_id)
        meta = json.loads(row["meta_json"] or "{}")
        out = {"job_id": job_id, "kind": row["kind"], "state": row["status"], "exit_code": row["exit_code"],
               "error": row["error"], "created_at": row["created_at"], "started_at": row["started_at"],
               "finished_at": row["finished_at"], "unit_name": row["unit_name"],
               "queue_position": store.queue_position(c, job_id),
               "cancel_requested": row["cancel_requested_at"] is not None,
               "snapshot_error": meta.get("snapshot_error"), "workspace": None}
        if ws is not None:
            out["workspace"] = {"state": ws["state"], "branch": ws["branch"], "base_branch": ws["base_branch"],
                                "base_commit_resolved": ws["base_commit_resolved"], "error": ws["error"],
                                "snapshot_at": ws["snapshot_at"]}
        return out

    def health(self) -> dict:
        with self._c() as c:
            return {"slots": {"limit": store.MAX_SLOTS, "active": store.active_count(c)},
                    "running_by_kind": store.active_by_kind(c), "queued_by_kind": store.queued_by_kind(c),
                    "zombie_units": sorted(self.zombies)}

    # ---------- cancel ----------
    def cancel(self, job_id: str) -> dict:
        with self._c() as c:
            row = store.get_job(c, job_id)
            if row is None or row["kind"] != "engineering":
                raise JobError(404, "job not found")
            st = row["status"]
            if st in TERMINAL:
                return self._view(c, job_id)
            if st == "queued":
                if store.transition(c, job_id, "queued", "cancelled", finished_at=time.time(),
                                    error="cancelled before start"):
                    store.add_event(c, job_id, "job.cancelled", {"when": "queued"})
                    workspaces.clean_inbox(self.root, job_id)
                return self._view(c, job_id)
            store.update_fields(c, job_id, cancel_requested_at=time.time())
            if st == "starting":  # the scheduler is creating the workspace; it checks the flag afterwards
                store.add_event(c, job_id, "job.cancel_requested", {"when": "starting"})
        if st == "running":
            with self._lock:
                self._request_stop(job_id)
        with self._c() as c:
            return self._view(c, job_id)

    def _request_stop(self, job_id: str) -> None:
        rc, d = workspaces.run_json(self.ctl, "stop", job_id)
        with self._c() as c:
            store.add_event(c, job_id, "job.cancel_requested", {"when": "running", "stopped": bool(d.get("stopped"))})
            if d.get("stopped"):
                row = store.get_job(c, job_id)
                if row is not None and row["status"] == "running":
                    self._poll_running(c, row)
            else:
                store.update_fields(c, job_id, error="cancel requested but the unit is still active")

    # ---------- the tick ----------
    def tick_once(self) -> None:
        with self._lock:
            with self._c() as c:
                for row in c.execute("SELECT * FROM tasks WHERE kind='engineering' AND status='running' "
                                     "ORDER BY created_at").fetchall():
                    self._poll_running(c, row)
                head = store.next_queued(c)
                if head is not None and head["kind"] == "engineering" and store.claim_slot(c, head["task_id"]):
                    self._start_job(c, head["task_id"])

    def _fail(self, c, job: str, error: str, ws_state: str = "failed") -> None:
        if store.transition(c, job, ("starting", "running"), "failed", finished_at=time.time(), error=error):
            if store.get_workspace(c, job) is not None:
                store.workspace_set(c, job, state=ws_state, error=error)
            store.add_event(c, job, "job.failed", {"error": error})
        workspaces.clean_inbox(self.root, job)

    def _start_job(self, c, job: str) -> None:
        row = store.get_job(c, job)
        store.add_event(c, job, "workspace.creating", {})
        rc, d = workspaces.run_json(self.ctl, "workspace-create", job)
        if rc != 0 or not d.get("ok"):
            return self._fail(c, job, f"workspace_create_failed: {d.get('error', f'exit {rc}')}")
        store.workspace_set(c, job, job_id=job, repo_key=d.get("repo_key") or "", repo_url=d.get("repo_url") or "",
                            base_branch=d.get("base_branch") or "", base_commit_requested=d.get("base_commit_requested"),
                            base_commit_resolved=d.get("base_commit_resolved") or "", branch=d.get("branch") or "",
                            path=d.get("path") or str(workspaces.workspace_dir(self.root, job)), state="creating")
        if store.get_job(c, job)["cancel_requested_at"] is not None:  # cancelled while the workspace was created
            store.transition(c, job, "starting", "cancelled", finished_at=time.time(), error="cancelled during start")
            store.add_event(c, job, "job.cancelled", {"when": "starting"})
            store.workspace_set(c, job, state="retained")
            self._snapshot(c, job)
            return workspaces.clean_inbox(self.root, job)
        rc, d = workspaces.run_json(self.ctl, "workspace-verify", job, "--initial")
        if rc != 0 or not d.get("ok"):
            self._snapshot(c, job)
            return self._fail(c, job, f"workspace_verify_failed: {','.join(d.get('errors', [])) or rc}")
        store.workspace_set(c, job, state="ready")
        store.add_event(c, job, "workspace.ready", {"branch": d.get("branch"), "base": d.get("base")})
        rc, d = workspaces.run_json(self.ctl, "start", job, str(row["timeout_s"]))
        if rc != 0 or not d.get("ok"):
            self._snapshot(c, job)
            return self._fail(c, job, f"start_failed: {d.get('error', f'exit {rc}')}")
        store.transition(c, job, "starting", "running", unit_name=d.get("unit"), started_at=time.time())
        store.workspace_set(c, job, state="active")
        store.add_event(c, job, "job.started", {"unit": d.get("unit"), "timeout_s": row["timeout_s"]})
        workspaces.clean_inbox(self.root, job)

    def _snapshot(self, c, job: str) -> str | None:
        """Best effort. A snapshot failure never changes the job's terminal state; it is recorded."""
        if not self.snapshot or store.get_workspace(c, job) is None:
            return None
        rc, d = workspaces.run_json(self.ctl, "snapshot", job)
        err = None if rc == 0 and d.get("ok") else (d.get("error") or f"exit {rc}")
        row = store.get_job(c, job)
        meta = json.loads(row["meta_json"] or "{}")
        meta["snapshot_error"] = err
        store.update_fields(c, job, meta_json=json.dumps(meta))
        if err is None:
            m = d.get("path", "")
            store.workspace_set(c, job, snapshot_at=d.get("snapshot_at") or time.time(),
                                patch_path=f"{m}/changes.diff", untracked_path=f"{m}/untracked.tar",
                                manifest_path=f"{m}/manifest.json")
            store.add_event(c, job, "snapshot.created", {"diff_bytes": d.get("diff_bytes"),
                                                         "untracked_files": d.get("untracked_files")})
        else:
            store.add_event(c, job, "snapshot.failed", {"error": err})
        return err

    def _finalize(self, c, row, final: str, exit_code=None, error=None) -> None:
        job = row["task_id"]
        self._snapshot(c, job)
        self.ctl("stop", job)  # collect the unit (systemd keeps exited/failed units until stopped)
        if store.transition(c, job, ("running", "starting"), final, exit_code=exit_code, error=error,
                            finished_at=time.time()):
            if store.get_workspace(c, job) is not None:
                store.workspace_set(c, job, state="retained")
            store.add_event(c, job, f"job.{final}", {"exit_code": exit_code, "error": error})

    def _poll_running(self, c, row) -> None:
        job, cancelled = row["task_id"], row["cancel_requested_at"] is not None
        rc, st = workspaces.run_json(self.ctl, "status", job)
        if rc != 0 or "active_state" not in st:
            return  # transient failure of the control call: decide next tick, never guess
        active, sub, result = st["active_state"], st.get("sub_state"), st.get("result")
        code = st.get("exit_code")
        loaded = st.get("loaded", True)
        if active == "active" and sub == "running":
            if cancelled:  # a previous stop did not take effect: try again
                workspaces.run_json(self.ctl, "stop", job)
            return
        if active in ("activating", "deactivating", "reloading"):
            return
        if active == "active" and sub == "exited":
            return self._finalize(c, row, "completed", exit_code=code if code is not None else 0)
        if active == "failed" or (active == "inactive" and loaded and result not in (None, "", "success")):
            if result == "timeout":
                return self._finalize(c, row, "timed_out", exit_code=code, error=f"exceeded timeout of {row['timeout_s']} s")
            return self._finalize(c, row, "failed", exit_code=code, error=f"dsh exited with code {code} ({result})")
        # inactive and gone: stopped by us (cancel) or vanished underneath us
        if cancelled:
            return self._finalize(c, row, "cancelled", error="cancelled by request")
        self._finalize(c, row, "interrupted", error="unit disappeared without a terminal record")

    # ---------- restart reconciliation ----------
    def reconcile_startup(self) -> dict:
        """Never leave orphans, never re-run: stop every unit of an in-flight engineering job, then mark it
        interrupted (or leave it running as a surfaced zombie if systemd will not stop it)."""
        summary = {"interrupted": [], "zombies": [], "workspaces_missing": []}
        with self._lock, self._c() as c:
            rows = c.execute("SELECT * FROM tasks WHERE kind='engineering' AND status IN ('starting','running')").fetchall()
            for row in rows:
                job = row["task_id"]
                rc, d = workspaces.run_json(self.ctl, "stop", job)
                if rc == 0 and d.get("stopped"):
                    self._snapshot(c, job)
                    if store.transition(c, job, ("starting", "running"), "interrupted", finished_at=time.time(),
                                        error="bridge restarted while the job was in flight; not re-run automatically"):
                        if store.get_workspace(c, job) is not None:
                            store.workspace_set(c, job, state="retained")
                        store.add_event(c, job, "job.interrupted", {"reason": "bridge_restart"})
                        summary["interrupted"].append(job)
                else:
                    self.zombies.add(job)
                    store.update_fields(c, job, error="zombie unit")
                    store.add_event(c, job, "job.zombie", {})
                    summary["zombies"].append(job)
            for ws in c.execute("SELECT workspace_key, path, state FROM workspaces "
                                "WHERE state IN ('creating','ready','active','retained')").fetchall():
                if not Path(ws["path"]).exists():
                    store.workspace_set(c, ws["workspace_key"], state="missing")
                    summary["workspaces_missing"].append(ws["workspace_key"])
        return summary
