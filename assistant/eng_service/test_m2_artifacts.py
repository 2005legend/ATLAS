"""Task 14: durable execution artifacts (patch / untracked / manifest).

Unit tests use a private database and a fake bridge; route tests use the module TestClient
against the app's own database (each test creates its own session and execution).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import app as eng
import artifacts
import bridge_client
import m2_schema

H = {"Authorization": "Bearer eng-test-token"}
NAMES = {"patch": "changes.diff", "untracked": "untracked.tar", "manifest": "manifest.json"}


@pytest.fixture(scope="module")
def client():
    with TestClient(eng.app) as c:
        yield c


@pytest.fixture()
def db(tmp_path):
    conn = sqlite3.connect(tmp_path / "eng.db", isolation_level=None)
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


def _execution(c, state="completed"):
    ts = eng.now_iso()
    sid = c.execute("INSERT INTO sessions (title, repo, base_branch, created_at, updated_at)"
                    " VALUES ('s','demo','main',?,?)", (ts, ts)).lastrowid
    tid = c.execute("INSERT INTO tasks (session_id, objective, state, created_at, updated_at)"
                    " VALUES (?,?,?,?,?)", (sid, "work", "running", ts, ts)).lastrowid
    eid = c.execute(
        "INSERT INTO executions (session_id, task_id, job_id, workspace_key, repo_key, base_branch,"
        " role, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (sid, tid, "eng-0123456789abcdef", "eng-0123456789abcdef", "atlas", "main",
         "engineer", state, ts, ts)).lastrowid
    return dict(c.execute("SELECT * FROM executions WHERE id=?", (eid,)).fetchone())


def _events(c, sid):
    return [json.loads(r["payload"]) for r in
            c.execute("SELECT payload FROM events WHERE session_id=? AND type LIKE 'artifact.%'"
                      " ORDER BY seq", (sid,))]


class FakeBridge:
    """Serves an explicit listing and writes listed content (or a hash/length lie)."""

    def __init__(self, files=None, listing=None, lie_sha=None, lie_bytes=None, error=None):
        self.files = files or {}
        self.listing = listing
        self.lie_sha = lie_sha or {}
        self.lie_bytes = lie_bytes or {}
        self.error = error
        self.downloads = []

    def artifacts(self, job_id):
        if self.listing is not None:
            return {"job_id": job_id, "artifacts": self.listing}
        out = []
        for kind, data in self.files.items():
            out.append({"kind": kind, "name": NAMES[kind], "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest()})
        return {"job_id": job_id, "artifacts": out}

    def download(self, job_id, kind, dest):
        self.downloads.append(kind)
        if self.error:
            raise self.error
        data = self.files[kind]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return {"path": str(dest), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _listing(kind, data, sha=None, nbytes=None):
    return {"kind": kind, "name": NAMES[kind], "bytes": nbytes if nbytes is not None else len(data),
            "sha256": sha if sha is not None else hashlib.sha256(data).hexdigest()}


# ---------- store ----------
def test_store_writes_files_rows_and_events(db, tmp_path):
    ex = _execution(db)
    root = tmp_path / "artifacts"
    bridge = FakeBridge({"patch": b"diff --git a b\n", "manifest": b'{"files": 1}'})
    with locked(db):
        rows = artifacts.store_artifacts(db, ex, bridge, root=root)

    assert [r["kind"] for r in rows] == ["patch", "manifest"]
    for row in rows:
        path = root / row["rel_path"]
        assert path.read_bytes() == bridge.files[row["kind"]]
        assert path.stat().st_size == row["bytes"]
        assert row["sha256"] == hashlib.sha256(bridge.files[row["kind"]]).hexdigest()
    stored = _events(db, ex["session_id"])
    assert [e["kind"] for e in stored] == ["patch", "manifest"]
    assert all(not e.get("error") for e in stored)
    assert db.execute("SELECT state FROM executions WHERE id=?", (ex["id"],)).fetchone()[0] == "completed"


def test_hash_mismatch_is_rejected_and_file_not_kept(db, tmp_path):
    ex = _execution(db)
    root = tmp_path / "artifacts"
    data = b"diff --git a b\n"
    bridge = FakeBridge({"patch": data, "manifest": b"{}"},
                        lie_sha={"patch": "0" * 64})
    listing = [_listing("patch", data, sha="0" * 64), _listing("manifest", b"{}")]
    bridge.listing = listing
    with locked(db):
        rows = artifacts.store_artifacts(db, ex, bridge, root=root)

    assert [r["kind"] for r in rows] == ["manifest"]
    assert not (root / str(ex["session_id"]) / str(ex["id"]) / NAMES["patch"]).exists()
    errors = [e for e in _events(db, ex["session_id"]) if e.get("error")]
    assert errors and errors[0]["kind"] == "patch"


def test_length_mismatch_is_rejected(db, tmp_path):
    ex = _execution(db)
    bridge = FakeBridge({"patch": b"abc"})
    bridge.listing = [_listing("patch", b"abc", nbytes=99)]
    with locked(db):
        rows = artifacts.store_artifacts(db, ex, bridge, root=tmp_path / "artifacts")
    assert rows == []
    assert artifacts.list_artifacts(db, ex["id"]) == []


def test_oversize_file_is_metadata_only_and_truncated(db, tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "MAX_FILE_BYTES", 10)
    monkeypatch.setattr(artifacts, "MAX_EXECUTION_BYTES", 1_000)
    ex = _execution(db)
    bridge = FakeBridge({"patch": b"0123456789ABCDEF"})
    with locked(db):
        rows = artifacts.store_artifacts(db, ex, bridge, root=tmp_path / "artifacts")
    assert bridge.downloads == []
    assert len(rows) == 1 and rows[0]["truncated"] and rows[0]["rel_path"] == ""
    with pytest.raises(ValueError):
        artifacts.artifact_path(db, rows[0]["id"], root=tmp_path / "artifacts")


def test_execution_budget_truncates_later_artifacts(db, tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "MAX_FILE_BYTES", 1_000)
    monkeypatch.setattr(artifacts, "MAX_EXECUTION_BYTES", 150)
    ex = _execution(db)
    bridge = FakeBridge({"patch": b"a" * 90, "manifest": b"b" * 90})
    with locked(db):
        rows = artifacts.store_artifacts(db, ex, bridge, root=tmp_path / "artifacts")
    assert [r["kind"] for r in rows] == ["patch", "manifest"]
    assert rows[0]["truncated"] == 0 and rows[1]["truncated"] == 1
    assert bridge.downloads == ["patch"]


def test_download_failure_emits_event_and_does_not_alter_execution(db, tmp_path):
    ex = _execution(db)
    bridge = FakeBridge({"patch": b"x", "manifest": b"{}"},
                        error=bridge_client.BridgeUnavailable(0, "down"))
    with locked(db):
        rows = artifacts.store_artifacts(db, ex, bridge, root=tmp_path / "artifacts")
    assert rows == []
    errors = [e for e in _events(db, ex["session_id"]) if e.get("error")]
    assert {e["kind"] for e in errors} == {"patch", "manifest"}
    row = db.execute("SELECT * FROM executions WHERE id=?", (ex["id"],)).fetchone()
    assert row["state"] == "completed" and row["error"] is None


def test_second_finalize_does_not_duplicate_rows_or_downloads(db, tmp_path):
    ex = _execution(db)
    bridge = FakeBridge({"patch": b"p", "manifest": b"m"})
    with locked(db):
        first = artifacts.store_artifacts(db, ex, bridge, root=tmp_path / "artifacts")
    with locked(db):
        second = artifacts.store_artifacts(db, ex, bridge, root=tmp_path / "artifacts")
    assert [r["id"] for r in first] == [r["id"] for r in second]
    assert bridge.downloads == ["patch", "manifest"]
    assert db.execute("SELECT COUNT(*) FROM engineering_artifacts WHERE execution_id=?",
                      (ex["id"],)).fetchone()[0] == 2


def test_artifact_path_rejects_row_tampering(db, tmp_path):
    ex = _execution(db)
    bridge = FakeBridge({"patch": b"p"})
    with locked(db):
        rows = artifacts.store_artifacts(db, ex, bridge, root=tmp_path / "artifacts")
    db.execute("UPDATE engineering_artifacts SET rel_path='../../outside.txt' WHERE id=?", (rows[0]["id"],))
    with pytest.raises(ValueError):
        artifacts.artifact_path(db, rows[0]["id"], root=tmp_path / "artifacts")


# ---------- routes ----------
def _session(client):
    r = client.post("/sessions", headers=H, json={"title": "artifact route", "repo": "demo",
                                                  "base_branch": "main"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _execute(client, sid):
    tid = client.post(f"/sessions/{sid}/tasks", headers=H, json={"objective": "work"}).json()["task"]["id"]
    r = client.post(f"/tasks/{tid}/execute", headers=H)
    assert r.status_code == 201, r.text
    return r.json()["execution"]


def test_artifact_routes_list_and_download(client, monkeypatch):
    ex = _execute(client, _session(client))
    bridge = FakeBridge({"patch": b"diff\n", "manifest": b"{}"})
    with eng.tx() as c:
        rows = artifacts.store_artifacts(c, ex, bridge)

    assert client.get(f"/executions/{ex['id']}/artifacts").status_code == 401
    listed = client.get(f"/executions/{ex['id']}/artifacts", headers=H)
    assert listed.status_code == 200, listed.text
    assert [a["kind"] for a in listed.json()["artifacts"]] == ["patch", "manifest"]

    patch = next(a for a in listed.json()["artifacts"] if a["kind"] == "patch")
    assert client.get(f"/artifacts/{patch['id']}").status_code == 401
    r = client.get(f"/artifacts/{patch['id']}", headers=H)
    assert r.status_code == 200 and r.content == b"diff\n"
    assert "attachment" in r.headers["content-disposition"]
    assert "changes.diff" in r.headers["content-disposition"]
    assert r.headers["x-content-sha256"] == rows[0]["sha256"]


def test_artifact_download_rejects_tampered_row(client):
    ex = _execute(client, _session(client))
    with eng.tx() as c:
        rows = artifacts.store_artifacts(c, ex, FakeBridge({"patch": b"p"}))
    with eng.tx() as c:
        c.execute("UPDATE engineering_artifacts SET rel_path='../../etc/passwd' WHERE id=?", (rows[0]["id"],))
    assert client.get(f"/artifacts/{rows[0]['id']}", headers=H).status_code == 404


def test_artifact_routes_404_unknown_ids(client):
    assert client.get("/executions/999999/artifacts", headers=H).status_code == 404
    assert client.get("/artifacts/999999", headers=H).status_code == 404
