"""Bridge poll loop: submit queued executions, stream their logs, notice terminal states.

The poller never holds a database transaction while it talks to the bridge. Reads and writes are
short, per-execution, and offset updates happen in the same transaction as the events they describe.
"""
from __future__ import annotations

import asyncio
import base64
import threading
import time
from typing import Any, Callable

import bridge_client
import diffs
import executions

MAX_TEXT = 3500
MAX_EVENTS_PER_SEC = 20
MAX_DRAIN_ROUNDS = 8       # log chunks (64 KiB each) fetched per tick while a job is running
MAX_FINAL_ROUNDS = 64      # ... and when the job has finished: the tail must reach VM 1 before it is closed
FINAL_MAX_EVENTS = 400     # event budget for that final drain (about 1.4 MB of text); beyond it, aggregate markers
DEFAULT_INTERVAL = 2.0
MAX_BACKOFF = 30.0
OUTPUT_STREAMS = ("stdout", "stderr")


def _app():
    import app  # lazy: avoids a circular import when app pulls this module in at startup
    return app


def backoff_delay(failures: int, interval: float = DEFAULT_INTERVAL, cap: float = MAX_BACKOFF) -> float:
    if failures <= 0:
        return 0.0
    return min(interval * (2 ** (failures - 1)), cap)


def ingest_logs(c, execution: Any, logs: dict, *, now: Callable[[], float] | None = None,
                window: dict | None = None, max_events: int = MAX_EVENTS_PER_SEC) -> tuple[int, int]:
    """Append new stdout/stderr bytes as `execution.output` events and advance the offsets.

    Each event carries at most MAX_TEXT characters. `window` enforces the per-execution budget of
    MAX_EVENTS_PER_SEC events in a one-second window; pieces over budget are described by one
    aggregate event (`count`, `dropped_bytes`) and their bytes are still accounted for by the
    offset, so nothing is re-read and nothing is silently lost from the offset's point of view.
    """
    app = _app()
    clock = now or time.monotonic
    fresh = c.execute("SELECT stdout_offset, stderr_offset FROM executions WHERE id=?",
                      (execution["id"],)).fetchone()
    offsets = {
        "stdout": int(fresh["stdout_offset"]) if fresh else int(execution["stdout_offset"] or 0),
        "stderr": int(fresh["stderr_offset"]) if fresh else int(execution["stderr_offset"] or 0),
    }
    for stream in OUTPUT_STREAMS:
        chunk = (logs or {}).get(stream)
        after = offsets[stream]
        if not chunk:
            continue
        raw = chunk.get("data_b64") or ""
        nxt = int(chunk.get("next", after))
        if not raw:
            offsets[stream] = nxt
            continue
        text = base64.b64decode(raw).decode("utf-8", errors="replace")
        pieces = [text[i:i + MAX_TEXT] for i in range(0, len(text), MAX_TEXT)] or [""]

        dropped: list[str] = []
        if window is not None:
            moment = clock()
            if window.get("started") is None or moment - float(window["started"]) >= 1.0:
                window["started"], window["used"] = moment, 0
            budget = max(0, max_events - int(window.get("used", 0)))
            if len(pieces) > budget:
                dropped, pieces = pieces[budget:], pieces[:budget]
                window["used"] = max_events
            else:
                window["used"] = int(window.get("used", 0)) + len(pieces)

        cursor = after
        for piece in pieces:
            app.add_event(c, execution["session_id"], "execution.output", "bridge",
                          {"execution_id": execution["id"], "task_id": execution["task_id"],
                           "stream": stream, "offset": cursor, "text": piece})
            cursor += len(piece.encode("utf-8"))
        if dropped:
            app.add_event(c, execution["session_id"], "execution.output", "bridge",
                          {"execution_id": execution["id"], "task_id": execution["task_id"],
                           "stream": stream, "offset": cursor, "aggregate": True,
                           "count": len(dropped),
                           "dropped_bytes": sum(len(p.encode("utf-8")) for p in dropped)})
        offsets[stream] = nxt

    c.execute("UPDATE executions SET stdout_offset=?, stderr_offset=?, updated_at=? WHERE id=?",
              (offsets["stdout"], offsets["stderr"], app.now_iso(), execution["id"]))
    return offsets["stdout"], offsets["stderr"]


class Poller:
    def __init__(self, bridge: bridge_client.BridgeClient, *, interval: float = DEFAULT_INTERVAL,
                 max_backoff: float = MAX_BACKOFF, diff_interval: float | None = 5.0,
                 read: Callable | None = None, tx: Callable | None = None,
                 now: Callable[[], float] | None = None):
        self.bridge = bridge
        self.interval = interval
        self.max_backoff = max_backoff
        self.diff_interval = diff_interval
        self._read = read
        self._tx = tx
        self._now = now or time.monotonic
        self._failures: dict[int, int] = {}
        self._next_at: dict[int, float] = {}
        self._lagged: set[int] = set()
        self._submitted: set[int] = set()
        self._windows: dict[int, dict] = {}
        self._diff_at: dict[int, float] = {}
        self._diff_digest: dict[int, str] = {}
        self._locks: dict[int, threading.Lock] = {}
        self._stop = threading.Event()

    # ---------- plumbing ----------
    def _read_ctx(self):
        return (self._read or _app().read)()

    def _tx_ctx(self):
        return (self._tx or _app().tx)()

    def _lock(self, eid: int) -> threading.Lock:
        return self._locks.setdefault(eid, threading.Lock())

    def _window(self, eid: int) -> dict:
        return self._windows.setdefault(eid, {"started": None, "used": 0})

    def _backing_off(self, eid: int) -> bool:
        return self._next_at.get(eid, 0.0) > self._now()

    def _note_failure(self, eid: int) -> None:
        failures = self._failures.get(eid, 0) + 1
        self._failures[eid] = failures
        self._next_at[eid] = self._now() + backoff_delay(failures, self.interval, self.max_backoff)

    def _note_success(self, eid: int) -> None:
        self._failures.pop(eid, None)
        self._next_at.pop(eid, None)
        self._lagged.discard(eid)

    def _lag(self, c, execution, reason: str) -> None:
        if execution["id"] in self._lagged:
            return
        self._lagged.add(execution["id"])
        _app().add_event(c, execution["session_id"], "execution.stream_lag", "bridge",
                         {"execution_id": execution["id"], "job_id": execution["job_id"],
                          "reason": str(reason)[:300]})

    def _failure(self, execution, reason: str) -> None:
        self._note_failure(execution["id"])
        with self._tx_ctx() as c:
            fresh = c.execute("SELECT * FROM executions WHERE id=?", (execution["id"],)).fetchone()
            if fresh is not None and fresh["state"] in ("queued", "running"):
                self._lag(c, fresh, reason)

    def _terminal(self, execution, bridge_state: str, **kw) -> None:
        with self._tx_ctx() as c:
            fresh = c.execute("SELECT * FROM executions WHERE id=?", (execution["id"],)).fetchone()
            if fresh is None or fresh["state"] in executions.TERMINAL_STATES:
                return
            executions.apply_terminal(c, fresh, bridge_state, **kw)
        self._submitted.discard(execution["id"])

    # ---------- work ----------
    def poll_once(self) -> dict:
        with self._read_ctx() as c:
            queued = [dict(r) for r in c.execute(
                "SELECT * FROM executions WHERE state='queued' ORDER BY id").fetchall()]
            running = [dict(r) for r in c.execute(
                "SELECT * FROM executions WHERE state='running' ORDER BY id").fetchall()]
        summary = {"submitted": 0, "polled": 0}
        for ex in queued:
            if self._backing_off(ex["id"]):
                continue
            if ex["id"] in self._submitted:
                summary["polled"] += 1
                self._poll(ex)
            elif self._submit(ex):
                self._submitted.add(ex["id"])
                summary["submitted"] += 1
        for ex in running:
            if self._backing_off(ex["id"]):
                continue
            summary["polled"] += 1
            self._poll(ex)
        return summary

    def _submit(self, execution) -> bool:
        try:
            with self._read_ctx() as c:
                spec = executions.submission_spec(c, execution)
        except ValueError as exc:
            self._terminal(execution, "failed", error=str(exc))
            return False
        try:
            view = self.bridge.submit(spec)
        except bridge_client.BridgeNotFound:
            self._terminal(execution, "lost", error="bridge has no record of this job")
            return False
        except bridge_client.BridgeUnavailable as exc:
            self._failure(execution, exc.detail)
            return False
        except bridge_client.BridgeError as exc:
            self._terminal(execution, "failed", error=f"bridge rejected the job: {exc.detail}")
            return False
        self._note_success(execution["id"])
        if isinstance(view, dict) and view.get("state") == "running":
            with self._tx_ctx() as c:
                fresh = c.execute("SELECT * FROM executions WHERE id=?", (execution["id"],)).fetchone()
                if fresh is not None and fresh["state"] == "queued":
                    executions.mark_started(c, fresh)
        return True

    def _drain(self, execution, *, final: bool) -> bool:
        """Fetch and ingest log chunks until both streams are at their end. Offsets are persisted after
        every chunk, so an interruption loses nothing and repeats nothing. While the job runs this is
        bounded (MAX_DRAIN_ROUNDS per tick); once it has finished the bound is much larger and the
        event budget bigger, because nothing will read this execution's output after it is closed.
        Returns True when the output is fully read, False when the round limit was hit first."""
        eid, job = execution["id"], execution["job_id"]
        rounds = MAX_FINAL_ROUNDS if final else MAX_DRAIN_ROUNDS
        budget = FINAL_MAX_EVENTS if final else MAX_EVENTS_PER_SEC
        window = {"started": None, "used": 0} if final else self._window(eid)
        for _ in range(rounds):
            with self._read_ctx() as c:
                row = c.execute("SELECT state, stdout_offset, stderr_offset FROM executions WHERE id=?",
                                (eid,)).fetchone()
            if row is None or row["state"] not in ("queued", "running"):
                return True
            out_before, err_before = int(row["stdout_offset"] or 0), int(row["stderr_offset"] or 0)
            logs = self.bridge.logs(job, out_before, err_before)
            if not logs:
                return True
            with self._tx_ctx() as c:
                fresh = c.execute("SELECT * FROM executions WHERE id=?", (eid,)).fetchone()
                if fresh is None or fresh["state"] not in ("queued", "running"):
                    return True
                out_after, err_after = ingest_logs(c, fresh, logs, now=self._now, window=window,
                                                   max_events=budget)
            at_end = all((logs.get(s) or {}).get("eof", True) for s in OUTPUT_STREAMS)
            if at_end or (out_after, err_after) == (out_before, err_before):
                return True  # the end, or no progress: never spin on a stalled chunk
        return False

    def _poll(self, execution) -> None:
        job = execution["job_id"]
        eid = execution["id"]
        with self._lock(eid):
            try:
                view = self.bridge.status(job)
                if not isinstance(view, dict):
                    self._failure(execution, "bridge returned no job state")
                    return
                state = view.get("state")
                final = state in executions.BRIDGE_TERMINAL
                with self._tx_ctx() as c:  # the started marker goes first, so it precedes the output
                    fresh = c.execute("SELECT * FROM executions WHERE id=?", (eid,)).fetchone()
                    if fresh is None or fresh["state"] not in ("queued", "running"):
                        self._submitted.discard(eid)
                        return
                    if state == "running" and fresh["state"] == "queued":
                        executions.mark_started(c, fresh)
                drained = self._drain(execution, final=final)
            except bridge_client.BridgeNotFound:
                self._terminal(execution, "lost", error="bridge has no record of this job")
                return
            except bridge_client.BridgeUnavailable as exc:  # includes rejected credentials: an outage, not a verdict
                self._failure(execution, exc.detail)
                return
            except bridge_client.BridgeError as exc:
                self._failure(execution, exc.detail)
                return
            self._note_success(eid)
            if final and drained:  # close only after the last byte of output has been ingested
                with self._tx_ctx() as c:
                    fresh = c.execute("SELECT * FROM executions WHERE id=?", (eid,)).fetchone()
                    if fresh is None or fresh["state"] not in ("queued", "running"):
                        self._submitted.discard(eid)
                        return
                    executions.apply_terminal(c, fresh, state, exit_code=view.get("exit_code"),
                                              error=view.get("error"))
                self._submitted.discard(eid)
            self._poll_diff(execution)

    def _poll_diff(self, execution) -> None:
        """Every `diff_interval` seconds, fetch the worker's diff and emit one event per real change."""
        if not self.diff_interval or not hasattr(self.bridge, "diff"):
            return
        now = self._now()
        last = self._diff_at.get(execution["id"])
        if last is not None and now - last < self.diff_interval:
            return
        self._diff_at[execution["id"]] = now
        try:
            view = self.bridge.diff(execution["job_id"], include_untracked=False)
        except bridge_client.BridgeError:
            return  # a missing or locked workspace shows up honestly in the diff routes
        current = diffs.digest(view)
        previous = self._diff_digest.get(execution["id"])
        self._diff_digest[execution["id"]] = current
        if previous is None or previous == current:
            return
        with self._tx_ctx() as c:
            fresh = c.execute("SELECT * FROM executions WHERE id=?", (execution["id"],)).fetchone()
            if fresh is None or fresh["state"] not in ("queued", "running", "completed"):
                return
            _app().add_event(c, execution["session_id"], "diff.updated", "bridge",
                             {"execution_id": execution["id"], "task_id": execution["task_id"],
                              "digest": current, "head": view.get("head"),
                              "files": len(view.get("files") or [])})

    # ---------- loop ----------
    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        self._stop.clear()
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(self.poll_once)
            except Exception:  # one bad tick must not kill the poller
                pass
            await asyncio.sleep(self.interval)
