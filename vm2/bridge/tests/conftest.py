"""Shared fixtures for the DSH bridge tests. Everything runs against a temporary DSH_BRIDGE_ROOT; no sudo,
no systemd and no real dsh-ctl are touched (ctl is replaced by a recorder)."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

BRIDGE_DIR = Path(__file__).resolve().parents[1]
_ROOT = Path(tempfile.mkdtemp(prefix="bridge-test-"))
for d in ("bridge", "inbox", "jobs", "workspaces", "snapshots", "results", "logs"):
    (_ROOT / d).mkdir(parents=True, exist_ok=True)
(_ROOT / "bridge" / "token").write_text("test-token\n")
os.environ["DSH_BRIDGE_ROOT"] = str(_ROOT)          # must be set before the bridge is imported
os.environ["BRIDGE_SCHEDULER"] = "0"                           # tests call Scheduler.tick_once() themselves
os.environ["BRIDGE_LEGACY_WORKER"] = "0"                       # ... and app.legacy_step()
os.environ.setdefault("OLLAMA_URL", "http://127.0.0.1:9")      # unreachable: health reports it, quickly
os.environ.setdefault("FREELLMAPI_URL", "http://127.0.0.1:9")
sys.path.insert(0, str(BRIDGE_DIR))

import app as bridge_app  # noqa: E402

H = {"Authorization": "Bearer test-token"}


@pytest.fixture(scope="session")
def headers() -> dict:
    return dict(H)


@pytest.fixture(scope="session")
def bridge_root() -> Path:
    return _ROOT


@pytest.fixture(scope="session")
def client(bridge_root):
    from fastapi.testclient import TestClient
    with TestClient(bridge_app.app) as c:
        yield c


class FakeCtl:
    """Stands in for dsh-ctl: records every call and returns scripted results."""

    def __init__(self):
        self.calls: list[tuple] = []
        self._status: dict[str, dict] = {}
        self._results: dict[str, subprocess.CompletedProcess] = {}

    def script(self, job: str, status_json: dict) -> None:
        self._status[job] = status_json

    def result(self, op: str, returncode: int = 0, stdout="", stderr="") -> None:
        self._results[op] = subprocess.CompletedProcess(["dsh-ctl", op], returncode, stdout, stderr)

    def __call__(self, *args, text: bool = True, **kw):
        self.calls.append(args)
        op = args[0] if args else ""
        if op == "status" and len(args) > 1 and args[1] in self._status:
            return subprocess.CompletedProcess(["dsh-ctl", *args], 0, json.dumps(self._status[args[1]]), "")
        if op in self._results:
            return self._results[op]
        empty = "" if text else b""
        return subprocess.CompletedProcess(["dsh-ctl", *args], 0, empty, empty)


@pytest.fixture
def fake_ctl(monkeypatch):
    fake = FakeCtl()
    for name in ("app", "jobs", "workspaces", "api_jobs", "diffs"):
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, "ctl"):
            monkeypatch.setattr(mod, "ctl", fake)
    return fake
