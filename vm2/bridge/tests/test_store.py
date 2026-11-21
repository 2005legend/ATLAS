"""M2 bridge schema: additive migration, slot authority, FIFO, compare-and-set transitions, job events."""
import hashlib
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

import store

LEGACY_DDL = """CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, objective TEXT NOT NULL,
    input_context TEXT NOT NULL DEFAULT '', input_files TEXT NOT NULL DEFAULT '{}',
    allowed_tools TEXT NOT NULL, timeout_s INTEGER NOT NULL, workspace_id TEXT NOT NULL,
    status TEXT NOT NULL, exit_code INTEGER, result TEXT, error TEXT,
    artifact_references TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL, started_at REAL, finished_at REAL)"""
MIGRATE = Path(__file__).resolve().parents[1] / "migrate_m2.py"


def legacy_db(path: Path) -> Path:
    c = sqlite3.connect(path)
    c.execute(LEGACY_DDL)
    c.execute("INSERT INTO tasks (task_id, objective, allowed_tools, timeout_s, workspace_id, status, created_at) "
              "VALUES ('task-aaaaaaaaaaaa','old','[]',60,'task-aaaaaaaaaaaa','completed',1.0)")
    c.commit()
    c.close()
    return path


def add_job(conn, job_id, status="queued", created=None, kind="engineering"):
    store.create_job(conn, {"task_id": job_id, "objective": "x", "allowed_tools": "[]", "timeout_s": 60,
                            "workspace_id": job_id, "status": status, "created_at": created or time.time(),
                            "kind": kind})


@pytest.fixture
def conn(tmp_path):
    c = store.connect(legacy_db(tmp_path / "tasks.db"))
    store.init_schema(c)
    yield c
    c.close()


def test_schema_is_additive_and_idempotent(tmp_path):
    c = store.connect(legacy_db(tmp_path / "t.db"))
    first = store.init_schema(c)
    second = store.init_schema(c)
    cols = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
    assert {"kind", "unit_name", "stdout_path", "stderr_path", "meta_json", "workspace_key",
            "cancel_requested_at"} <= cols
    assert first and second == []
    assert tuple(c.execute("SELECT kind, meta_json FROM tasks WHERE task_id='task-aaaaaaaaaaaa'").fetchone()) == ("legacy", "{}")
    assert c.execute("SELECT value FROM schema_meta WHERE key='m2_applied'").fetchone()[0] == "1"
    assert {"workspaces", "job_events", "schema_meta"} <= {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert store.pending_changes(c) == []


def test_job_event_seq_is_unique(conn):
    add_job(conn, "eng-0000000000000001")
    assert store.add_event(conn, "eng-0000000000000001", "created", {"a": 1}) == 1
    assert store.add_event(conn, "eng-0000000000000001", "queued", {}) == 2
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO job_events (job_id, seq, type, payload, created_at) VALUES (?,?,?,?,?)",
                     ("eng-0000000000000001", 1, "dup", "{}", time.time()))


def test_next_queued_is_fifo_with_tie_break(conn):
    add_job(conn, "eng-00000000000000bb", created=10.0)
    add_job(conn, "eng-00000000000000aa", created=10.0)
    add_job(conn, "task-000000000009", created=5.0, kind="legacy")
    assert store.next_queued(conn)["task_id"] == "task-000000000009"
    store.transition(conn, "task-000000000009", "queued", "cancelled")
    assert store.next_queued(conn)["task_id"] == "eng-00000000000000aa"


def test_claim_slot_caps_at_two_and_keeps_fifo(conn):
    for i, created in enumerate((1.0, 2.0, 3.0)):
        add_job(conn, f"eng-000000000000000{i}", created=created)
    assert not store.claim_slot(conn, "eng-0000000000000001")       # not the oldest queued: refused
    assert store.claim_slot(conn, "eng-0000000000000000")
    assert store.claim_slot(conn, "eng-0000000000000001")
    assert store.active_count(conn) == 2
    assert not store.claim_slot(conn, "eng-0000000000000002")       # third waits: cap is 2
    store.transition(conn, "eng-0000000000000000", "starting", "failed")
    assert store.claim_slot(conn, "eng-0000000000000002")
    assert not store.claim_slot(conn, "eng-0000000000000002")       # already claimed: never twice


def test_legacy_claim_refused_when_engineering_holds_both_slots(conn):
    add_job(conn, "eng-00000000000000a1", created=1.0)
    add_job(conn, "eng-00000000000000a2", created=2.0)
    add_job(conn, "task-00000000000b", created=3.0, kind="legacy")
    assert store.claim_slot(conn, "eng-00000000000000a1") and store.claim_slot(conn, "eng-00000000000000a2")
    assert not store.claim_slot(conn, "task-00000000000b")


def test_transition_is_compare_and_set(conn):
    add_job(conn, "eng-00000000000000c1")
    assert store.transition(conn, "eng-00000000000000c1", "queued", "starting", unit_name="dsh-eng-00000000000000c1")
    assert not store.transition(conn, "eng-00000000000000c1", "queued", "cancelled")
    assert store.transition(conn, "eng-00000000000000c1", ("starting", "running"), "cancelled")
    row = store.get_job(conn, "eng-00000000000000c1")
    assert row["status"] == "cancelled" and row["unit_name"] == "dsh-eng-00000000000000c1"


def test_idempotency_lookup_and_workspace_upsert(conn):
    store.create_job(conn, {"task_id": "eng-00000000000000d1", "idempotency_key": "eng:7:1", "objective": "x",
                            "allowed_tools": "[]", "timeout_s": 60, "workspace_id": "eng-00000000000000d1",
                            "status": "queued", "created_at": time.time(), "kind": "engineering"})
    assert store.by_idem(conn, "eng:7:1")["task_id"] == "eng-00000000000000d1"
    assert store.by_idem(conn, "eng:7:2") is None
    store.workspace_set(conn, "eng-00000000000000d1", job_id="eng-00000000000000d1", repo_key="atlas",
                        repo_url="/srv/atlas/repos/atlas.git", base_branch="main", base_commit_resolved="",
                        branch="atlas/1/a", path="/x", state="creating")
    store.workspace_set(conn, "eng-00000000000000d1", state="ready", base_commit_resolved="abc")
    ws = store.get_workspace(conn, "eng-00000000000000d1")
    assert ws["state"] == "ready" and ws["base_commit_resolved"] == "abc" and ws["created_at"] <= ws["updated_at"]


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_migration_cli_check_apply_check(tmp_path):
    db = legacy_db(tmp_path / "prod-copy.db")
    before = _sha(db)
    run = lambda *a: subprocess.run([sys.executable, str(MIGRATE), "--db", str(db), "--backup-dir",
                                     str(tmp_path / "bk"), *a], capture_output=True, text=True)
    chk = run("--check")
    assert chk.returncode == 0 and chk.stdout.startswith("pending") and _sha(db) == before
    app = run("--apply")
    assert app.returncode == 0, app.stderr
    assert "applied" in app.stdout and list((tmp_path / "bk").glob("pre-m2-tasks-*.db"))
    assert run("--check").stdout.startswith("applied")
    assert "applied (nothing to do)" in run("--apply").stdout
