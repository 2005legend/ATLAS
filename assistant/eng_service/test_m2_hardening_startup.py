"""Hardening: startup with an unreachable bridge asks once, changes nothing, and is not delayed per execution."""
from __future__ import annotations

import app as eng
import bridge_client
from test_m2_startup import FakeBridge, _seed, db  # noqa: F401


def test_startup_with_an_unreachable_bridge_asks_once_not_once_per_execution(db):
    for n in range(3):
        _seed(db, "eng-" + str(n) * 16)
    bridge = FakeBridge(error=bridge_client.BridgeUnavailable(0, "no route to host"))
    eng.startup_sequence(bridge=bridge)
    assert len(bridge.calls) == 1
    states = [r[0] for r in db.execute("SELECT state FROM executions")]
    assert states == ["queued"] * 3
    assert db.execute("SELECT COUNT(*) FROM tasks WHERE state='interrupted'").fetchone()[0] == 0
