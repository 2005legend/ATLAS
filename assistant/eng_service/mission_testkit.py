"""Shared fixture for the mission tests: a fresh database, a crew with scripted parts, and an HTTP client."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app as eng
from mission import crew as crew_mod, fakes, store

FULL = {"Authorization": f"Bearer {eng.TOKEN}"}
INTAKE = {"Authorization": "Bearer intake-token-for-tests"}


class Kit:
    def __init__(self, path, **script):
        self.path, self.http = path, TestClient(eng.app)       # no lifespan: tests drive the crew themselves
        self.boot(**script)

    def boot(self, **script):
        """(Re)start the service on the same database, as after a crash."""
        eng._bridge = None
        eng.startup_sequence()
        self.llm, self.web, self.pa = fakes.FakeLLM(**script), fakes.FakeWeb(), fakes.FakePA()
        self.crew = eng._crew = crew_mod.Crew(eng, self.llm, self.web, self.pa)
        return self

    def go(self, timeout=20):
        self.crew.run_until_idle(timeout)
        return self

    def call(self, method, path, want=200, headers=FULL, **kw):
        r = self.http.request(method, "/mission" + path, headers=headers, **kw)
        assert r.status_code == want, f"{method} {path}: {r.status_code} {r.text[:400]}"
        return r.json()

    def goal(self, text="Do small models reason?", **kw):
        return self.call("POST", "/goals", 201, json={"goal": text, "kind": "research", **kw})["id"]

    def get(self, gid):
        return self.call("GET", f"/goals/{gid}")

    def state(self, gid):
        return self.get(gid)["goal"]["state"]

    def tasks(self, gid, kind=None):
        return [t for t in reversed(self.get(gid)["tasks"]) if kind in (None, t["kind"])]

    def pending(self):
        return self.call("GET", "/approvals")["approvals"]

    def decide(self, aid, ok, note=""):
        return self.call("POST", f"/approvals/{aid}", json={"approved": ok, "note": note})

    def now(self):
        """Skip backoff waits."""
        with eng.tx() as c:
            c.execute("UPDATE mc_tasks SET not_before=0")

    def sql(self, q, *a):
        with eng.tx() as c:
            return [dict(r) for r in c.execute(q, a).fetchall()]


@pytest.fixture()
def kit(tmp_path, monkeypatch):
    monkeypatch.setattr(eng, "ROOT", tmp_path)
    monkeypatch.setattr(eng, "DB_PATH", tmp_path / "eng.db")
    real = eng.db

    def fast_db():                     # same database code, without waiting for the disk on every commit
        c = real()
        c.execute("PRAGMA synchronous=OFF")
        return c
    monkeypatch.setattr(eng, "db", fast_db)
    (tmp_path / "intake-token").write_text("intake-token-for-tests\n")
    store.know_secret("super-secret-gateway-key-123")
    k = Kit(tmp_path / "eng.db")
    yield k
    k.crew.stopping.set()
    k.crew.pool.shutdown(wait=True)
    eng._crew = eng._bridge = eng._poller = None
