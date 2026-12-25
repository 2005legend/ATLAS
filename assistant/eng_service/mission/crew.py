"""Runs the team: claims tasks, gives each agent a guarded context, and commits results behind a claim fence."""
from __future__ import annotations

import hashlib
import logging
import shlex
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import bridge_client
import diffs
import executions

from . import agents, config, contracts, llm, ops, pa, store, web
from .team import TEAM

log = logging.getLogger("mission")


class Stopped(Exception):
    """The task is no longer ours (cancelled or taken over): drop the work silently."""


class Paused(Exception):
    """The goal was paused or the service is stopping: hand the task back."""


class Ctx:
    """Everything an agent may touch. Each call is a checkpoint: ownership, pause, time and budget are re-checked."""

    def __init__(self, crew: "Crew", task: dict):
        self.crew, self.task, self.web = crew, task, crew.web
        self.brief = contracts.Brief.model_validate_json(task["brief"])
        self.agent = TEAM[task["agent"]]
        self.deadline = time.monotonic() + task["timeout_s"]
        self._calls = 0
        with crew.eng.read() as c:
            self.goal = dict(store.goal_row(c, task["session_id"]))

    def checkpoint(self, step: str) -> None:
        eng = self.crew.eng
        with eng.tx() as c:
            if not store.owns(c, self.task):
                raise Stopped()
            if self.crew.stopping.is_set() or store.goal_row(c, self.task["session_id"])["paused"]:
                raise Paused("service stopping" if self.crew.stopping.is_set() else "goal paused")
            if time.monotonic() > self.deadline:
                raise agents.Exhausted(f"time budget of {self.task['timeout_s']} s used up")
            used = c.execute("SELECT COALESCE(SUM(tokens_in+tokens_out),0) FROM mc_runs WHERE session_id=?",
                             (self.task["session_id"],)).fetchone()[0]
            if self.goal["token_budget"] and used > self.goal["token_budget"]:
                raise agents.Exhausted(f"the goal's model budget of {self.goal['token_budget']} is used up")
            ts = eng.now_iso()
            c.execute("UPDATE tasks SET heartbeat_at=?, claim_expires_at=? WHERE id=?",
                      (ts, eng._lease_until(store.LEASE_S), self.task["id"]))
            c.execute("UPDATE mc_runs SET heartbeat_at=?, step=? WHERE id=?", (ts, step[:160], self.task["run_id"]))

    # -- model
    def llm(self, system: str, user: str, max_tokens: int = 1800, tier: str = "") -> str:
        self.checkpoint("thinking")
        started = time.monotonic()
        r = self.crew.llm.chat(tier or self.agent.tier, system, user, max_tokens)
        with self.crew.eng.tx() as c:
            c.execute("UPDATE mc_runs SET model=?, tokens_in=tokens_in+?, tokens_out=tokens_out+?, cost=cost+? WHERE id=?",
                      (r.model[:120], r.tokens_in, r.tokens_out, r.cost, self.task["run_id"]))
            self._log(c, "model", {"prompt_chars": len(system) + len(user), "model": r.model}, r.text[:600], True, started)
        return r.text

    def ask(self, system: str, user: str, model, max_tokens: int = 1800, tier: str = ""):
        return llm.ask_json(lambda s, u, n: self.llm(s, u, n, tier), system, user, model, max_tokens)

    # -- tools
    def tool(self, name: str, fn, args: dict, describe):
        if name not in self.agent.tools:
            raise agents.Refused(f"{self.agent.name} is not allowed to use {name}")
        if name not in self.brief.tools and name not in ("diff_read", "code_read"):
            raise agents.Refused(f"{name} is not in this task's brief")
        if self._calls >= self.brief.budget.tool_calls and name not in ("diff_read", "code_read"):
            raise web.ToolError("tool budget used up")
        self._calls += 1
        self.checkpoint(f"{name}: {next(iter(args.values()), '')}")
        started = time.monotonic()
        try:
            out = fn()
        except Exception as e:
            with self.crew.eng.tx() as c:
                self._log(c, name, args, f"{type(e).__name__}: {e}", False, started)
            raise
        with self.crew.eng.tx() as c:
            self._log(c, name, args, describe(out), True, started)
        return out

    def calls_left(self) -> int:
        return self.brief.budget.tool_calls - self._calls

    def _log(self, c, tool: str, args: dict, out: str, ok: bool, started: float) -> None:
        c.execute("INSERT INTO mc_calls (run_id, tool, input, output, ok, ms, created_at) VALUES (?,?,?,?,?,?,?)",
                  (self.task["run_id"], tool, store.clean_json(args)[:600], store.clean(out)[:600], int(ok),
                   int((time.monotonic() - started) * 1000), self.crew.eng.now_iso()))

    # -- data
    def today(self) -> str:
        return datetime.now(config.tz()).strftime("%d %B %Y")

    def handoffs(self, kind: str) -> list[dict]:
        with self.crew.eng.read() as c:
            return store.handoffs(c, self.task["session_id"], kind)

    def failed_investigations(self) -> list[str]:
        with self.crew.eng.read() as c:
            return [r[0] for r in c.execute("SELECT m.title FROM tasks t JOIN mc_tasks m ON m.task_id=t.id WHERE t.session_id=?"
                                            " AND m.kind='investigate' AND t.state='failed'", (self.task["session_id"],))]

    def sources(self) -> dict[int, dict]:
        with self.crew.eng.read() as c:
            return {r["id"]: dict(r) for r in c.execute("SELECT * FROM mc_sources WHERE session_id=?", (self.task["session_id"],))}

    def save_source(self, url, title, provider, published, scope, text, flagged) -> int:
        eng, sid = self.crew.eng, self.task["session_id"]
        with eng.tx() as c:
            if not store.owns(c, self.task):
                raise Stopped()
            c.execute("INSERT OR IGNORE INTO mc_sources (session_id, task_id, url, title, provider, published, scope, sha256,"
                      " flagged, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (sid, self.task["id"], url, store.clean(" ".join(title.split()))[:300] or url, provider, published, scope,
                       hashlib.sha256(text.encode()).hexdigest(), int(flagged), eng.now_iso()))
            sid_ = c.execute("SELECT id FROM mc_sources WHERE session_id=? AND url=?", (sid, url)).fetchone()[0]
            store.event(c, sid, "source.added", self.agent.key, task_id=self.task["id"], title=title[:140], provider=provider,
                        flagged=bool(flagged))
            return sid_

    def artifact(self, kind: str) -> dict | None:
        with self.crew.eng.read() as c:
            r = c.execute("SELECT * FROM mc_artifacts WHERE session_id=? AND kind=? ORDER BY version DESC LIMIT 1",
                          (self.task["session_id"], kind)).fetchone()
            return dict(r) if r else None

    def recall(self, text: str) -> list[str]:
        with self.crew.eng.read() as c:
            return store.recall(c, text)

    def goal_title(self, c) -> str:
        return store.goal_row(c, self.task["session_id"])["title"]

    def pa_read(self, what: str) -> dict:
        if self.crew.pa is None:
            raise llm.Outage("the assistant service is not configured")
        return self.crew.pa.read(what)

    def read_diff(self, execution_id: int) -> dict:
        bridge = self.crew.bridge()
        if bridge is None:
            raise llm.Outage("the VM 2 bridge is not configured")
        with self.crew.eng.read() as c:
            ex = dict(executions.get_execution(c, execution_id))
            if ex["session_id"] != self.task["session_id"]:
                raise agents.Refused("that execution belongs to another goal")
        try:
            view = diffs.execution_diff(bridge, ex, include_untracked=True)      # names, counts and new files; no patch text
            with tempfile.TemporaryDirectory(prefix="mission-diff-") as tmp:
                try:
                    got = bridge.download(ex["job_id"], "patch", Path(tmp) / "changes.diff")
                    view["patch"] = Path(got["path"]).read_text(encoding="utf-8", errors="replace")
                except bridge_client.BridgeNotFound:
                    view["patch"] = ""
            return view
        except bridge_client.BridgeUnavailable as e:
            raise llm.Outage(f"VM 2 bridge: {e.detail}") from None


class Crew:
    def __init__(self, eng, model, web_: web.Web, assistant: pa.Assistant | None, workers: int = 5, interval: float = 1.0):
        self.eng, self.llm, self.web, self.pa, self.interval = eng, model, web_, assistant, interval
        self.stopping = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="crew")
        self.workers, self.active, self._lock = workers, 0, threading.Lock()
        self.thread: threading.Thread | None = None
        self.ops = ops.Ops(self)
        self.last_tick = self._woke = 0.0

    @classmethod
    def from_env(cls, eng) -> "Crew":
        eps = llm.endpoints_from_env()
        assistant = pa.from_env()
        for s in [e.key for e in eps] + [eng.TOKEN, config.read_secret(eng.ROOT / "intake-token"),
                                         config.read_secret(config.secret_file("ENG_BRIDGE_TOKEN_FILE")),
                                         config.read_secret(config.secret_file("MISSION_PA_TOKEN_FILE", "/data/pa/token"))]:
            store.know_secret(s)

        def spent() -> float:
            with eng.read() as c:
                return store.spent_today(c)
        return cls(eng, llm.Client(eps, spent_today=spent), web.Web(), assistant)

    def bridge(self):
        return self.eng._bridge

    def wake_vm2(self) -> None:
        """VM 2 pauses when idle. Run the configured wake command (the project's wake_vm2.py), at most every three minutes."""
        cmd = config.env("MISSION_WAKE_CMD")
        with self._lock:
            if not cmd or time.time() - self._woke < 180:
                return
            self._woke = time.time()

        def run() -> None:
            try:
                r = subprocess.run(shlex.split(cmd), capture_output=True, timeout=150, stdin=subprocess.DEVNULL)
                ok = r.returncode == 0
            except (OSError, subprocess.TimeoutExpired) as e:
                ok = False
                log.warning("wake command failed: %s", type(e).__name__)
            if ok:        # it is up again: do not sit out the backoff
                with self.eng.tx() as c:
                    c.execute("UPDATE mc_tasks SET not_before=0 WHERE outage_since IS NOT NULL")
        threading.Thread(target=run, name="wake-vm2", daemon=True).start()

    # -- lifecycle
    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="crew-dispatch", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=5)
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _loop(self) -> None:
        while not self.stopping.wait(self.interval):
            try:
                self.tick()
            except Exception:                      # one bad tick must not stop the team
                log.exception("mission tick failed")

    def tick(self) -> int:
        """One pass: housekeeping, DSH jobs, then as many claims as there are free workers."""
        self.last_tick = time.time()
        with self.eng.tx() as c:
            store.expire_leases(c)
            self._builds(c)
            self._executions(c)
        self._cancel_jobs()
        self.ops.tick()
        n = 0
        while True:
            with self._lock:
                if self.active >= self.workers:
                    return n
            with self.eng.tx() as c:
                task = store.claim(c)
            if task is None:
                return n
            with self._lock:
                self.active += 1
            self.pool.submit(self._run, task)
            n += 1

    def _run(self, task: dict) -> None:
        try:
            self.run_task(task)
        except Exception:
            log.exception("task %s crashed outside its handler", task["id"])     # the lease will expire and requeue it
        finally:
            with self._lock:
                self.active -= 1

    def run_task(self, task: dict) -> None:
        eng = self.eng
        error, how = "", None
        try:
            result = agents.HANDLERS[task["kind"]](Ctx(self, task))
            with eng.tx() as c:
                if not store.owns(c, task):
                    raise Stopped()
                self._commit(c, task, result)
            return
        except Stopped:
            how, error = "stopped", "cancelled or taken over"
        except Paused as e:
            how, error = "release", str(e)
        except llm.Outage as e:
            how, error = "outage", str(e)
        except (agents.Exhausted, agents.Refused) as e:
            how, error = "fail", str(e)
        except Exception as e:
            how, error = "retry", f"{type(e).__name__}: {e}"
        if how == "outage":
            self.wake_vm2()
        with eng.tx() as c:
            if how == "stopped" or not store.owns(c, task):
                store.end_run(c, task["run_id"], "stopped", error)
            elif how == "release":
                store.release(c, task, error)
            elif how == "outage":
                store.outage(c, task, error)
            else:
                store.fail(c, task, error, retry=how == "retry")

    def _commit(self, c, task: dict, result: agents.Result) -> None:
        """Handoffs, follow-up tasks and completion are one transaction. An invalid handoff fails the attempt."""
        handoffs = list(result.handoffs)
        c.execute("SAVEPOINT work")
        if result.apply:
            handoffs += result.apply(c) or []
        for to, kind, payload in handoffs:
            ok, why = store.handoff(c, task, to, kind, payload)
            if not ok:
                c.execute("ROLLBACK TO work")
                store.handoff(c, task, to, kind, payload)          # keep only the rejected record
                store.fail(c, task, f"handoff to {to} was rejected: {why}", retry=True)
                return
        c.execute("RELEASE work")
        store.complete(c, task, result.summary)

    # -- DSH jobs on VM 2: the M2 poller submits and follows them, this only starts and collects
    def _builds(self, c) -> None:
        for t in store.runnable(c, builds=True):
            if self.bridge() is None:
                note = "waiting: the VM 2 bridge is not configured (ENG_BRIDGE_URL and the bridge token)"
                if c.execute("SELECT note FROM mc_tasks WHERE task_id=?", (t["id"],)).fetchone()[0] != note:
                    store.event(c, t["session_id"], "task.waiting", "forge", task_id=t["id"], reason=note)
                c.execute("UPDATE mc_tasks SET not_before=?, note=? WHERE task_id=?", (time.time() + 60, note, t["id"]))
                continue
            executions.start_execution(c, t["id"], actor="forge")
            store.start_run(c, t, t["attempts"] + 1)
            store.event(c, t["session_id"], "task.started", "forge", task_id=t["id"], title=t["title"])
            store.refresh(c, t["session_id"])

    def _executions(self, c) -> None:
        rows = c.execute("SELECT t.id, t.session_id, t.attempts, t.review_state, t.error, r.id run_id, e.id ex, e.state es, e.exit_code,"
                         " e.job_id FROM mc_runs r JOIN tasks t ON t.id=r.task_id JOIN mc_tasks m ON m.task_id=t.id"
                         " JOIN executions e ON e.id=t.execution_id WHERE r.state='running' AND m.kind='build'"
                         " AND e.state NOT IN ('queued','running')").fetchall()
        for r in rows:
            store.end_run(c, r["run_id"], "done" if r["es"] == "completed" else "failed", None if r["es"] == "completed" else r["error"] or r["es"])
            if r["es"] == "completed" and r["review_state"] == "pending":
                branch = executions.branch_name(r["session_id"], r["id"], r["attempts"])
                store.handoff(c, {"id": r["id"], "session_id": r["session_id"], "agent": "forge", "run_id": r["run_id"]}, "argus",
                              "build_result", {"execution": r["ex"], "exit_code": r["exit_code"], "branch": branch})
                store.add_task(c, r["session_id"], "review_build", "Review the changes", contracts.Brief(
                    objective="Check the diff against the approved plan", expected_output="Verdict with specific issues",
                    tools=["diff_read"], budget=contracts.Budget(tool_calls=2, seconds=300, sources=0),
                    stop_when=["the whole diff was read"]), idem_key=f"review_build-{r['ex']}")
            store.refresh(c, r["session_id"])

    def _cancel_jobs(self) -> None:
        """Jobs whose goal was cancelled: tell the bridge until it confirms (also after an outage)."""
        bridge = self.bridge()
        if bridge is None:
            return
        with self.eng.read() as c:
            rows = [dict(r) for r in c.execute("SELECT e.* FROM executions e JOIN mc_goals g ON g.session_id=e.session_id"
                                               " WHERE g.state='cancelled' AND e.state IN ('queued','running')")]
        for ex in rows:
            last = getattr(self, "_cancelled_at", {})
            if time.time() - last.get(ex["id"], 0) < 15:
                continue
            self._cancelled_at = {**last, ex["id"]: time.time()}
            try:
                bridge.cancel(ex["job_id"])
            except bridge_client.BridgeNotFound:
                with self.eng.tx() as c:
                    executions.apply_terminal(c, ex, "cancelled", error="cancelled before it reached VM 2")
            except bridge_client.BridgeError:
                continue

    def run_until_idle(self, timeout: float = 60.0) -> None:
        """For tests and evaluations: work until nothing is runnable or running."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.tick()
            with self.eng.read() as c:
                busy = c.execute("SELECT COUNT(*) FROM tasks t JOIN mc_tasks m ON m.task_id=t.id JOIN mc_goals g ON"
                                 " g.session_id=t.session_id WHERE (t.state='running' AND t.review_state!='pending')"
                                 " OR (t.state='ready' AND m.not_before<=? AND g.paused=0)", (time.time(),)).fetchone()[0]
            if not busy and not self.active:
                return
            time.sleep(0.03)
        raise TimeoutError("the crew did not finish in time")


def snapshot(c) -> dict[str, dict]:
    """What each agent is doing now, from the tables (never guessed)."""
    out = {}
    paused = {r["agent"] for r in c.execute("SELECT agent FROM mc_agents WHERE paused=1")}
    for key in TEAM:
        runs = c.execute("SELECT r.*, m.title, g.title goal FROM mc_runs r JOIN mc_tasks m ON m.task_id=r.task_id JOIN mc_goals g ON"
                         " g.session_id=r.session_id WHERE r.agent=? AND r.state='running' ORDER BY r.id", (key,)).fetchall()
        last = c.execute("SELECT state, finished_at, error FROM mc_runs WHERE agent=? AND state!='running' ORDER BY id DESC LIMIT 1",
                         (key,)).fetchone()
        waiting = c.execute("SELECT m.note FROM tasks t JOIN mc_tasks m ON m.task_id=t.id WHERE m.agent=? AND t.state='ready' AND"
                            " m.note!='' ORDER BY t.id LIMIT 1", (key,)).fetchone()
        queued = c.execute("SELECT COUNT(*) FROM tasks t JOIN mc_tasks m ON m.task_id=t.id WHERE m.agent=? AND t.state='ready'",
                           (key,)).fetchone()[0]
        state = "working" if runs else "paused" if key in paused else "waiting" if waiting else "idle"
        out[key] = {"state": state, "paused": key in paused, "queued": queued, "note": waiting[0] if waiting else "",
                    "now": [{"task_id": r["task_id"], "goal_id": r["session_id"], "task": r["title"], "goal": r["goal"],
                             "step": r["step"], "since": r["started_at"]} for r in runs],
                    "last_run": dict(last) if last else None}
    return out

