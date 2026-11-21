"""Task 12: streaming bridge logs into M1 events, rate limits, outages, and the poll loop."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import sqlite3

import pytest

import app as eng
import bridge_client
import executions
import m2_schema
import streaming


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


def _session(c, base_branch="main"):
    ts = eng.now_iso()
    return c.execute("INSERT INTO sessions (title, repo, base_branch, created_at, updated_at)"
                     " VALUES ('s','demo',?,?,?)", (base_branch, ts, ts)).lastrowid


def _task(c, sid, objective="do the work", timeout_s=900):
    ts = eng.now_iso()
    return c.execute("INSERT INTO tasks (session_id, objective, timeout_s, created_at, updated_at)"
                     " VALUES (?,?,?,?,?)", (sid, objective, timeout_s, ts, ts)).lastrowid


def _execution(c, eid):
    return dict(c.execute("SELECT * FROM executions WHERE id=?", (eid,)).fetchone())


def _task_row(c, tid):
    return dict(c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())


def _events(c, sid, etype=None):
    rows = c.execute("SELECT * FROM events WHERE session_id=? ORDER BY seq", (sid,)).fetchall()
    out = [dict(r, payload=eng.json.loads(r["payload"])) for r in rows]
    return [e for e in out if etype is None or e["type"] == etype]


def _b64(text):
    return base64.b64encode(text.encode()).decode()


def _chunk(text, after):
    size = after + len(text.encode())
    return {"data_b64": _b64(text), "size": size, "next": size, "eof": True, "resync": False}


def _empty(after):
    return {"data_b64": "", "size": after, "next": after, "eof": True, "resync": False}


class FakeBridge:
    def __init__(self):
        self.view = {"state": "running"}
        self.error = None
        self.submit_error = None
        self.chunks = []
        self.submits = []
        self.status_calls = 0
        self.log_calls = []

    def submit(self, spec):
        self.submits.append(spec)
        if self.submit_error is not None:
            raise self.submit_error
        return {"state": "queued"}

    def status(self, job_id):
        self.status_calls += 1
        if self.error is not None:
            raise self.error
        return dict(self.view)

    def logs(self, job_id, stdout_after=0, stderr_after=0, limit=65536):
        self.log_calls.append((job_id, stdout_after, stderr_after))
        if self.error is not None:
            raise self.error
        if self.chunks:
            return self.chunks.pop(0)
        return {"stdout": _empty(stdout_after), "stderr": _empty(stderr_after)}


def _poller(db, bridge, **kw):
    kw.setdefault("interval", 0.0)
    return streaming.Poller(bridge, read=lambda: contextlib.nullcontext(db),
                            tx=lambda: locked(db), **kw)


def _queued(db):
    sid = _session(db)
    tid = _task(db, sid)
    with locked(db):
        ex = dict(executions.start_execution(db, tid))
    return sid, tid, ex


def _running(db):
    sid, tid, ex = _queued(db)
    with locked(db):
        row = db.execute("SELECT * FROM executions WHERE id=?", (ex["id"],)).fetchone()
        executions.mark_started(db, row)
    return sid, tid, _execution(db, ex["id"])


# ---------- submission ----------
def test_poll_submits_queued_with_the_task_spec_and_starts_once(db):
    sid = _session(db)
    tid = _task(db, sid, objective="do the work", timeout_s=9000)
    with locked(db):
        ex = dict(executions.start_execution(db, tid))
    bridge = FakeBridge()
    poller = _poller(db, bridge)

    poller.poll_once()
    assert len(bridge.submits) == 1
    spec = bridge.submits[0]
    assert spec["task_id"] == tid and spec["attempt"] == 1 and spec["session_id"] == sid
    assert spec["repo_key"] == executions.REPO_KEY
    assert spec["base_branch"] == "main"
    assert spec["branch"] == f"eng/s{sid}-t{tid}-a1"
    assert spec["prompt"] == "do the work"
    assert spec["timeout_s"] == 7200  # clamped to the bridge maximum
    assert _execution(db, ex["id"])["state"] == "queued"

    poller.poll_once()  # bridge now reports running
    ex2 = _execution(db, ex["id"])
    assert ex2["state"] == "running" and ex2["started_at"]
    poller.poll_once()
    assert len(_events(db, sid, "execution.started")) == 1


def test_submit_unavailable_keeps_the_job_queued_and_emits_lag_once(db):
    sid, tid, ex = _queued(db)
    bridge = FakeBridge()
    bridge.submit_error = bridge_client.BridgeUnavailable(0, "connection refused")
    poller = _poller(db, bridge)
    poller.poll_once()
    poller.poll_once()
    assert _execution(db, ex["id"])["state"] == "queued"
    assert _task_row(db, tid)["state"] == "running"
    assert len(_events(db, sid, "execution.stream_lag")) == 1


def test_submit_rejection_fails_honestly(db):
    sid, tid, ex = _queued(db)
    bridge = FakeBridge()
    bridge.submit_error = bridge_client.BridgeError(422, "invalid branch name")
    _poller(db, bridge).poll_once()
    assert _execution(db, ex["id"])["state"] == "failed"
    task = _task_row(db, tid)
    assert task["state"] == "failed" and "bridge rejected the job" in task["error"]
    assert _events(db, sid, "execution.failed")


# ---------- streaming ----------
def test_logs_stream_in_order_and_offsets_are_persisted(db):
    sid, tid, ex = _running(db)
    bridge = FakeBridge()
    bridge.chunks = [
        {"stdout": _chunk("first\n", 0), "stderr": _chunk("err1\n", 0)},
        {"stdout": _chunk("second\n", 6), "stderr": _empty(5)},
    ]
    poller = _poller(db, bridge)
    poller.poll_once()
    poller.poll_once()

    outputs = _events(db, sid, "execution.output")
    assert [e["payload"]["stream"] for e in outputs] == ["stdout", "stderr", "stdout"]
    assert [e["payload"]["text"] for e in outputs] == ["first\n", "err1\n", "second\n"]
    assert [e["payload"]["offset"] for e in outputs] == [0, 0, 6]
    assert [e["seq"] for e in _events(db, sid)] == sorted(e["seq"] for e in _events(db, sid))

    row = _execution(db, ex["id"])
    assert row["stdout_offset"] == 13 and row["stderr_offset"] == 5

    before = len(outputs)
    poller.poll_once()  # no new bytes
    assert len(_events(db, sid, "execution.output")) == before


def test_long_output_is_split_into_bounded_events(db):
    sid, tid, ex = _running(db)
    bridge = FakeBridge()
    bridge.chunks = [{"stdout": _chunk("x" * 8001, 0), "stderr": _empty(0)}]
    _poller(db, bridge).poll_once()
    texts = [e["payload"]["text"] for e in _events(db, sid, "execution.output")]
    assert [len(t) for t in texts] == [3500, 3500, 1001]
    assert [e["payload"]["offset"] for e in _events(db, sid, "execution.output")] == [0, 3500, 7000]
    assert _execution(db, ex["id"])["stdout_offset"] == 8001


def test_rate_cap_aggregates_excess_and_still_advances_offsets(db, monkeypatch):
    monkeypatch.setattr(streaming, "MAX_TEXT", 2)
    sid, tid, ex = _running(db)
    row = db.execute("SELECT * FROM executions WHERE id=?", (ex["id"],)).fetchone()
    window = {"started": 0.0, "used": 0}
    logs = {"stdout": _chunk("a" * 42, 0), "stderr": _empty(0)}  # 21 two-char pieces
    with locked(db):
        streaming.ingest_logs(db, row, logs, now=lambda: 0.5, window=window)

    events = _events(db, sid, "execution.output")
    plain = [e for e in events if not e["payload"].get("aggregate")]
    aggregate = [e for e in events if e["payload"].get("aggregate")]
    assert len(plain) == 20 and len(aggregate) == 1
    assert aggregate[0]["payload"]["count"] == 1
    assert aggregate[0]["payload"]["dropped_bytes"] == 2
    assert _execution(db, ex["id"])["stdout_offset"] == 42

    with locked(db):
        streaming.ingest_logs(db, row, {"stdout": _chunk("bbbb", 42), "stderr": _empty(0)},
                              now=lambda: 0.6, window=window)
    aggregates = [e for e in _events(db, sid, "execution.output") if e["payload"].get("aggregate")]
    assert aggregates[-1]["payload"]["count"] == 2  # budget for this second is exhausted
    assert _execution(db, ex["id"])["stdout_offset"] == 46


def test_bridge_outage_keeps_offsets_emits_one_lag_and_resumes(db):
    sid, tid, ex = _running(db)
    bridge = FakeBridge()
    bridge.chunks = [{"stdout": _chunk("before\n", 0), "stderr": _empty(0)}]
    poller = _poller(db, bridge)
    poller.poll_once()
    assert _execution(db, ex["id"])["stdout_offset"] == 7

    bridge.error = bridge_client.BridgeUnavailable(0, "down")
    poller.poll_once()
    poller.poll_once()
    assert _execution(db, ex["id"])["stdout_offset"] == 7
    assert len(_events(db, sid, "execution.stream_lag")) == 1

    bridge.error = None
    bridge.chunks = [{"stdout": _chunk("after\n", 7), "stderr": _empty(0)}]
    poller.poll_once()
    assert _execution(db, ex["id"])["stdout_offset"] == 13
    texts = [e["payload"]["text"] for e in _events(db, sid, "execution.output")]
    assert texts == ["before\n", "after\n"]
    assert len(_events(db, sid, "execution.stream_lag")) == 1


def test_bridge_404_is_lost_and_never_polled_again(db):
    sid, tid, ex = _running(db)
    bridge = FakeBridge()
    bridge.error = bridge_client.BridgeNotFound(404, "job not found")
    poller = _poller(db, bridge)
    poller.poll_once()
    assert _execution(db, ex["id"])["state"] == "lost"
    assert _task_row(db, tid)["state"] == "interrupted"
    calls = bridge.status_calls
    poller.poll_once()
    assert bridge.status_calls == calls


def test_completed_maps_once_after_the_final_output(db):
    sid, tid, ex = _running(db)
    bridge = FakeBridge()
    bridge.view = {"state": "completed", "exit_code": 0}
    bridge.chunks = [{"stdout": _chunk("done\n", 0), "stderr": _empty(0)}]
    poller = _poller(db, bridge)
    poller.poll_once()

    types = [e["type"] for e in _events(db, sid)]
    assert types.index("execution.output") < types.index("execution.completed")
    assert types.count("execution.completed") == 1
    assert _task_row(db, tid)["review_state"] == "pending"
    poller.poll_once()
    assert [e["type"] for e in _events(db, sid)].count("execution.completed") == 1


def test_backoff_delay_grows_and_caps():
    assert [streaming.backoff_delay(n, interval=2.0) for n in (1, 2, 3, 4, 5, 6)] == [2, 4, 8, 16, 30, 30]


def test_failed_poll_is_skipped_until_the_backoff_expires(db):
    sid, tid, ex = _running(db)
    clock = {"t": 100.0}
    bridge = FakeBridge()
    bridge.error = bridge_client.BridgeUnavailable(0, "down")
    poller = _poller(db, bridge, interval=2.0, now=lambda: clock["t"])

    poller.poll_once()
    assert bridge.status_calls == 1
    poller.poll_once()  # inside the 2 s backoff: no call
    assert bridge.status_calls == 1
    clock["t"] += 2.1
    poller.poll_once()
    assert bridge.status_calls == 2


def test_run_forever_polls_until_stopped(db):
    sid, tid, ex = _queued(db)
    bridge = FakeBridge()
    poller = _poller(db, bridge, interval=0.01)

    async def scenario():
        task = asyncio.create_task(poller.run_forever())
        await asyncio.sleep(0.05)
        poller.stop()
        await asyncio.wait_for(task, 2)

    asyncio.run(scenario())
    assert bridge.submits
