"""Harness smoke tests: the bridge imports against the temp root, health is open, tasks need the token,
and the fixture repo script produces the expected refs."""
import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURE = Path(__file__).resolve().parents[2] / "tests" / "fixture_repo.sh"


def test_health_is_open(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["bridge"] == "ok"


def test_tasks_need_token(client, headers):
    assert client.get("/tasks/task-000000000000").status_code == 401
    assert client.get("/tasks/task-000000000000", headers=headers).status_code == 404


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("git") is None, reason="needs bash and git")
def test_fixture_repo_refs(tmp_path):
    out = subprocess.run(["bash", str(FIXTURE), str(tmp_path)], capture_output=True, text=True, check=True)
    git = ["git", "--git-dir", out.stdout.strip()]
    branches = subprocess.run(git + ["branch", "--list"], capture_output=True, text=True).stdout
    tags = subprocess.run(git + ["tag"], capture_output=True, text=True).stdout.split()
    main, feature = subprocess.run(git + ["rev-parse", "main", "feature"], capture_output=True, text=True).stdout.split()
    assert "main" in branches and "feature" in branches and tags == ["v1"] and main != feature
    assert main == "dc12e2afb0ef4e4da937a7d755965fa810f85e9d"  # deterministic across machines
