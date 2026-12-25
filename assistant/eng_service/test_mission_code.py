"""The planner sees the real, relevant code, within a size limit, and says so when it cannot."""
from pathlib import Path

from mission import code, config, contracts
from mission_testkit import kit  # noqa: F401

GOAL = ("Add a read-only endpoint GET /stats/overdue to assistant/pa_service/app.py. It needs the same login as the other endpoints. It returns open tasks whose due"
        " date is before today in local time, most overdue first. Add tests to assistant/pa_service/test_app.py. Change nothing else.")
REPO = Path(__file__).resolve().parents[2]


def test_named_files_come_with_the_helpers_they_use():
    seen = code.excerpts(REPO, GOAL)
    assert "=== assistant/pa_service/app.py ===" in seen and "=== assistant/pa_service/test_app.py ===" in seen
    assert "import sqlite3" in seen and "def today_local" in seen and "A = [Depends(auth)]" in seen and "SELECT" in seen
    assert "@app.get(" in seen and "# table: CREATE TABLE IF NOT EXISTS tasks" in seen
    assert len(seen) < 13500


def test_without_a_path_the_right_file_is_found():
    assert "=== assistant/info_mcp/info_mcp.py ===" in code.excerpts(REPO, "Show the rain chance per hour in the weather forecast tool")


def test_a_longer_plan_is_still_a_plan():
    contracts.BuildPlan(title="Add it", objective="Add the endpoint and its tests", steps=["one"] * 18, acceptance=["tests pass"])


def test_missing_snapshot_is_admitted(tmp_path):
    assert code.excerpts(tmp_path / "none", GOAL) == "" and code.excerpts(tmp_path, GOAL) == ""


def test_plan_prompt_carries_the_code_or_the_warning(kit, monkeypatch):
    for root, warned in ((REPO, False), (REPO / "no-such-folder", True)):
        monkeypatch.setattr(config, "code_dir", lambda root=root: root)
        gid = kit.goal(("Without code: " if warned else "") + GOAL, kind="build")
        kit.go()
        body = kit.call("GET", f"/artifacts/{[a for a in kit.pending() if a['goal_id'] == gid][0]['payload']['artifact']}")["content"]
        assert kit.state(gid) == "awaiting_approval" and ("without seeing the code" in body) is warned
        used = kit.sql("SELECT output FROM mc_calls WHERE tool='code_read' ORDER BY id DESC LIMIT 1")[0]["output"]
        assert used.startswith("0 ") is warned
