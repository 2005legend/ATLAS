"""Hardening: a finished job's output is drained before the execution closes; rejected credentials lag, never fail."""
from __future__ import annotations

import bridge_client
import streaming
from test_m2_streaming import (FakeBridge, _b64, _chunk, _empty, _events, _execution, _poller, _queued,  # noqa: F401
                               _running, _task_row, db)


def _partial(text, after):
    """A chunk with more data still waiting behind it (eof=False)."""
    end = after + len(text.encode())
    return {"data_b64": _b64(text), "size": end + 1000, "next": end, "eof": False, "resync": False}


class EndlessBridge(FakeBridge):
    """Always has 4 more bytes of stdout, until `total` bytes have been served."""

    def __init__(self, total=None):
        super().__init__()
        self.total = total

    def logs(self, job_id, stdout_after=0, stderr_after=0, limit=65536):
        self.log_calls.append((job_id, stdout_after, stderr_after))
        if self.total is not None and stdout_after + 4 >= self.total:
            return {"stdout": _chunk("abcd", stdout_after), "stderr": _empty(stderr_after)}
        return {"stdout": _partial("abcd", stdout_after), "stderr": _empty(stderr_after)}


def test_a_finished_job_is_drained_to_eof_before_it_is_closed(db):
    sid, tid, ex = _running(db)
    bridge = FakeBridge()
    bridge.view = {"state": "completed", "exit_code": 0}
    bridge.chunks = [
        {"stdout": _partial("one\n", 0), "stderr": _empty(0)},
        {"stdout": _partial("two\n", 4), "stderr": _empty(0)},
        {"stdout": _chunk("three\n", 8), "stderr": _empty(0)},
    ]
    _poller(db, bridge).poll_once()

    texts = [e["payload"]["text"] for e in _events(db, sid, "execution.output")]
    assert texts == ["one\n", "two\n", "three\n"]
    row = _execution(db, ex["id"])
    assert row["state"] == "completed" and row["stdout_offset"] == 14
    assert [c[1] for c in bridge.log_calls] == [0, 4, 8]       # every call resumes at the persisted offset
    types = [e["type"] for e in _events(db, sid)]
    assert types.index("execution.completed") > max(i for i, t in enumerate(types) if t == "execution.output")


def test_a_running_job_catches_up_in_bounded_rounds(db, monkeypatch):
    monkeypatch.setattr(streaming, "MAX_DRAIN_ROUNDS", 3)
    sid, tid, ex = _running(db)
    bridge = EndlessBridge()
    poller = _poller(db, bridge)
    poller.poll_once()
    assert len(bridge.log_calls) == 3 and _execution(db, ex["id"])["state"] == "running"
    assert _execution(db, ex["id"])["stdout_offset"] == 12
    poller.poll_once()
    assert len(bridge.log_calls) == 6 and _execution(db, ex["id"])["stdout_offset"] == 24


def test_closing_is_deferred_while_output_remains_and_nothing_is_lost(db, monkeypatch):
    monkeypatch.setattr(streaming, "MAX_FINAL_ROUNDS", 2)
    sid, tid, ex = _running(db)
    bridge = EndlessBridge(total=12)
    bridge.view = {"state": "completed", "exit_code": 0}
    poller = _poller(db, bridge)

    poller.poll_once()                                        # two rounds only: 8 of 12 bytes
    assert _execution(db, ex["id"])["state"] == "running"
    assert _task_row(db, tid)["review_state"] == "none"
    poller.poll_once()                                        # the rest arrives, then it closes
    row = _execution(db, ex["id"])
    assert row["state"] == "completed" and row["stdout_offset"] == 12
    text = "".join(e["payload"]["text"] for e in _events(db, sid, "execution.output"))
    assert text == "abcd" * 3
    assert [e["type"] for e in _events(db, sid)].count("execution.completed") == 1


def test_the_final_drain_has_a_larger_event_budget_than_a_running_tick(db, monkeypatch):
    monkeypatch.setattr(streaming, "MAX_TEXT", 2)
    sid, tid, ex = _running(db)
    bridge = FakeBridge()
    bridge.view = {"state": "completed", "exit_code": 0}
    bridge.chunks = [{"stdout": _partial("a" * 42, 0), "stderr": _empty(0)},
                     {"stdout": _chunk("b" * 40, 42), "stderr": _empty(0)}]
    _poller(db, bridge).poll_once()
    events = _events(db, sid, "execution.output")
    assert len(events) == 41 and not any(e["payload"].get("aggregate") for e in events)  # 41 > 20/s, all kept
    assert "".join(e["payload"]["text"] for e in events) == "a" * 42 + "b" * 40


def test_a_chunk_that_makes_no_progress_cannot_hang_the_drain(db):
    sid, tid, ex = _running(db)
    bridge = FakeBridge()
    bridge.view = {"state": "completed", "exit_code": 0}

    def stuck(job_id, stdout_after=0, stderr_after=0, limit=65536):
        bridge.log_calls.append((job_id, stdout_after, stderr_after))
        return {"stdout": {"data_b64": "", "size": 99, "next": stdout_after, "eof": False, "resync": False},
                "stderr": _empty(stderr_after)}

    bridge.logs = stuck
    _poller(db, bridge).poll_once()
    assert len(bridge.log_calls) <= 2 and _execution(db, ex["id"])["state"] == "completed"


def test_credential_rejection_on_submit_keeps_the_work_and_says_why(db):
    sid, tid, ex = _queued(db)
    bridge = FakeBridge()
    bridge.submit_error = bridge_client.BridgeAuthError(401, "credentials rejected: invalid or missing bearer token")
    poller = _poller(db, bridge)
    poller.poll_once()
    poller.poll_once()
    assert _execution(db, ex["id"])["state"] == "queued"
    task = _task_row(db, tid)
    assert task["state"] == "running" and not task["error"]       # the work is NOT failed
    lag = _events(db, sid, "execution.stream_lag")
    assert len(lag) == 1 and "credentials rejected" in lag[0]["payload"]["reason"]

    bridge.submit_error = None                                    # the operator fixes the token
    poller.poll_once()
    assert len(bridge.submits) == 3
    assert _execution(db, ex["id"])["state"] in ("queued", "running")


def test_credential_rejection_while_polling_is_a_lag_not_a_failure(db):
    sid, tid, ex = _running(db)
    bridge = FakeBridge()
    bridge.error = bridge_client.BridgeAuthError(403, "credentials rejected: forbidden")
    poller = _poller(db, bridge)
    poller.poll_once()
    poller.poll_once()
    assert _execution(db, ex["id"])["state"] == "running" and _task_row(db, tid)["state"] == "running"
    assert len(_events(db, sid, "execution.stream_lag")) == 1
