"""GET /jobs/{id}/diff and /jobs/{id}/files: delegation to dsh-ctl, error mapping, path validation, bounds."""
import copy
import json
import subprocess

import pytest

from tests.test_api_jobs import H, body, env  # noqa: F401  (env is a fixture)
from tests.test_diffs import RAW


@pytest.fixture
def job(env):  # noqa: F811
    client, ctl, root = env
    j = client.post("/jobs", headers=H, json=body()).json()["job_id"]
    return client, ctl, j


def test_diff_and_files_need_the_token(job):
    client, _, j = job
    assert client.get(f"/jobs/{j}/diff").status_code == 401
    assert client.get(f"/jobs/{j}/files").status_code == 401


def test_diff_is_normalised_and_not_stale(job):
    client, ctl, j = job
    ctl.out["diff-json"] = (0, json.dumps(RAW) + "\n")
    r = client.get(f"/jobs/{j}/diff", headers=H)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["job_id"] == j and d["stale"] is False and len(d["digest"]) == 64 and d["untracked"] == ["u.txt"]
    assert ("diff-json", j) in ctl.calls and ("diff-json", j, "--untracked") not in ctl.calls
    assert client.get(f"/jobs/{j}/diff?include_untracked=1", headers=H).status_code == 200
    assert ("diff-json", j, "--untracked") in ctl.calls
    assert client.get(f"/jobs/{j}/diff?include_untracked=2", headers=H).status_code == 422


def test_diff_never_returns_unsafe_paths_even_if_dsh_ctl_did(job):
    client, ctl, j = job
    raw = copy.deepcopy(RAW)
    raw["files"].append({"path": ".git/config", "status": "M", "staged": False, "unstaged": True,
                         "additions": 1, "deletions": 0, "binary": False})
    ctl.out["diff-json"] = (0, json.dumps(raw))
    d = client.get(f"/jobs/{j}/diff", headers=H).json()
    assert all(".git" not in f["path"] for f in d["files"]) and d["dropped_unsafe_paths"] == 1


def test_index_lock_is_retried_once_then_409(job):
    client, ctl, j = job
    ok = (0, json.dumps(RAW))
    locked = (9, json.dumps({"ok": False, "error": "index_locked"}))
    ctl.seq["diff-json"] = [locked, ok]
    assert client.get(f"/jobs/{j}/diff", headers=H).status_code == 200            # transient: second attempt wins
    ctl.seq["diff-json"] = [locked, locked]
    r = client.get(f"/jobs/{j}/diff", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == "index_locked"
    assert len(ctl.ops("diff-json")) == 4


@pytest.mark.parametrize("rc,data,status,detail", [
    (10, {"ok": False, "error": "workspace_missing"}, 409, "workspace_unavailable"),
    (6, {"ok": False, "error": "git_failure"}, 502, "git_failure"),
    (0, {}, 502, "diff failed"),
])
def test_diff_error_mapping(job, rc, data, status, detail):
    client, ctl, j = job
    ctl.out["diff-json"] = (rc, json.dumps(data))
    r = client.get(f"/jobs/{j}/diff", headers=H)
    assert r.status_code == status and r.json()["detail"] == detail


def test_diff_timeout_is_504_and_unknown_job_is_404(job):
    client, ctl, j = job
    ctl.raises["diff-json"] = subprocess.TimeoutExpired("dsh-ctl", 20)
    assert client.get(f"/jobs/{j}/diff", headers=H).status_code == 504
    assert client.get("/jobs/eng-ffffffffffffffff/diff", headers=H).status_code == 404


def test_file_listing_comes_from_dsh_ctl(job):
    client, ctl, j = job
    listing = {"ok": True, "job": j, "total": 2, "truncated": False,
               "files": [{"path": "a.py", "size": 3, "mode": "644"}, {"path": "b.py", "size": 4, "mode": "644"}]}
    ctl.out["files-json"] = (0, json.dumps(listing))
    r = client.get(f"/jobs/{j}/files", headers=H).json()
    assert r["total"] == 2 and [f["path"] for f in r["files"]] == ["a.py", "b.py"] and "ok" not in r


def test_file_read_returns_redacted_text(job):
    client, ctl, j = job
    ctl.out["file-read"] = (0, b"print('hi')\nAuthorization: Bearer abcdefghijklmnop1234\ntoken = compute()\n")
    r = client.get(f"/jobs/{j}/files?path=src/app.py", headers=H).json()
    assert r["path"] == "src/app.py" and r["truncated"] is False and "print('hi')" in r["content"]
    assert "Bearer [redacted]" in r["content"] and "abcdefghijklmnop1234" not in r["content"]
    assert "token = compute()" in r["content"]                        # code stays readable
    assert ("file-read", j, "src/app.py") in ctl.calls


@pytest.mark.parametrize("path", ["../../etc/passwd", "/etc/passwd", ".git/config", "a/.git/x", "a\\b", "a//b", "x/./y"])
def test_file_read_rejects_unsafe_paths_before_calling_dsh_ctl(job, path):
    client, ctl, j = job
    assert client.get(f"/jobs/{j}/files", headers=H, params={"path": path}).status_code == 400
    assert ctl.ops("file-read") == []


@pytest.mark.parametrize("rc,status", [(3, 404), (4, 400), (2, 400), (6, 502)])
def test_file_read_error_mapping(job, rc, status):
    client, ctl, j = job
    ctl.out["file-read"] = (rc, b"")
    assert client.get(f"/jobs/{j}/files?path=x.txt", headers=H).status_code == status


def test_file_read_binary_is_415_and_large_files_are_truncated(job):
    client, ctl, j = job
    ctl.out["file-read"] = (0, b"\x00\x01\xff\xfe binary")
    assert client.get(f"/jobs/{j}/files?path=x.bin", headers=H).status_code == 415
    ctl.out["file-read"] = (0, b"a" * 200_001)
    r = client.get(f"/jobs/{j}/files?path=big.txt", headers=H).json()
    assert r["truncated"] is True and r["bytes"] == 200_000 and len(r["content"]) == 200_000
    ctl.raises["file-read"] = subprocess.TimeoutExpired("dsh-ctl", 20)
    assert client.get(f"/jobs/{j}/files?path=big.txt", headers=H).status_code == 504
    assert client.get(f"/jobs/{j}/files?path=" + "x" * 401, headers=H).status_code == 422
