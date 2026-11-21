"""Diff normalisation and path safety, including parsing of REAL `git` output (status v2 -z, numstat -z)."""
import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import diffs

CTL_PATH = Path(__file__).resolve().parents[2] / "dsh-ctl"
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@pytest.fixture(scope="module")
def ctlmod():
    try:
        loader = importlib.machinery.SourceFileLoader("dshctl_under_test", str(CTL_PATH))
        spec = importlib.util.spec_from_loader("dshctl_under_test", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod
    except AttributeError:
        pytest.skip("dsh-ctl needs POSIX os.geteuid (runs on VM 2)")


def git(repo, *args, raw=False):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                        "-c", "core.quotepath=off", *args], capture_output=True, check=True)
    return r.stdout if raw else r.stdout.decode()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    (r / "a.txt").write_text("one\ntwo\n")
    (r / "b.txt").write_text("delete me\n")
    (r / "old.txt").write_text("rename me\n")
    (r / "bin.dat").write_bytes(b"\x00\x01\x02base")
    (r / "src").mkdir()
    (r / "src" / "app.py").write_text("x = 1\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    (r / "a.txt").write_text("one\nTWO\nthree\n")              # M unstaged
    git(r, "rm", "-q", "b.txt")                                  # D staged
    git(r, "mv", "old.txt", "new.txt")                           # R staged
    (r / "bin.dat").write_bytes(b"\x00\x09changed\xff")          # M binary, unstaged
    (r / "c.txt").write_text("added\n")
    git(r, "add", "c.txt")                                       # A staged
    (r / "sp ace ünï.txt").write_text("unicode and spaces\n")    # untracked
    (r / "u.txt").write_text("untracked\n")
    return r


@needs_git
def test_parse_status_v2_on_real_git_output(ctlmod, repo):
    items = {i["path"]: i for i in ctlmod.parse_status_v2(
        git(repo, "status", "--porcelain=v2", "-z", "--untracked-files=all", raw=True))}
    assert (items["a.txt"]["x"], items["a.txt"]["y"], items["a.txt"]["kind"]) == (".", "M", "tracked")
    assert (items["b.txt"]["x"], items["b.txt"]["y"]) == ("D", ".")
    assert (items["c.txt"]["x"], items["c.txt"]["y"]) == ("A", ".")
    assert items["new.txt"]["kind"] == "renamed" and items["new.txt"]["old_path"] == "old.txt" and items["new.txt"]["x"] == "R"
    assert items["u.txt"]["kind"] == "untracked" and "sp ace ünï.txt" in items       # -z: no quoting of odd names
    assert items["bin.dat"]["y"] == "M"


@needs_git
def test_parse_numstat_on_real_git_output(ctlmod, repo):
    stats = ctlmod.parse_numstat(git(repo, "diff", "--numstat", "-z", "--find-renames", "HEAD", raw=True))
    assert stats["a.txt"] == (2, 1) and stats["b.txt"] == (0, 1)
    assert stats["bin.dat"] == (None, None)                      # binary: "-" "-"
    assert stats["new.txt"] == (0, 0)                            # pure rename: the -z rename record is consumed correctly
    assert "old.txt" not in stats and "c.txt" in stats


@needs_git
def test_a_filename_with_a_newline_is_dropped_not_returned(ctlmod, repo):
    if os.name == "nt":
        pytest.skip("newline in a file name needs POSIX")
    (repo / "bad\nname.txt").write_text("x")
    items = ctlmod.parse_status_v2(git(repo, "status", "--porcelain=v2", "-z", "--untracked-files=all", raw=True))
    names = [i["path"] for i in items]
    assert "bad\nname.txt" in names and ctlmod.clean_rel("bad\nname.txt") is None and ctlmod.clean_rel("u.txt") == "u.txt"


@pytest.mark.parametrize("rel", ["", "/etc/passwd", "../x", "a/../../x", "a/./b", "a//b", "..", ".", "a/", "a\\b", "a\0b",
                                 ".git/config", "src/.git/x", ".git", "C:/win", "a\nb", "x" * 401])
def test_validate_rel_rejects(rel):
    with pytest.raises(ValueError):
        diffs.validate_rel(rel)


@pytest.mark.parametrize("rel", ["a.txt", "src/app.py", "docs/notes.md", "sp ace/ünï.txt", ".github/workflows/ci.yml",
                                 "dir.git/file", "a..b", "x" * 200])
def test_validate_rel_accepts_ordinary_paths(rel):
    assert diffs.validate_rel(rel) == rel


def test_validate_path_contains_symlink_escapes(tmp_path):
    tree, outside = tmp_path / "tree", tmp_path / "outside"
    (tree / "sub").mkdir(parents=True)
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    (tree / "sub" / "ok.txt").write_text("ok")
    assert diffs.validate_path(tree, "sub/ok.txt") == (tree / "sub" / "ok.txt").resolve()
    try:
        os.symlink(outside, tree / "link_dir")
        os.symlink(outside / "secret.txt", tree / "link_file")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    for rel in ("link_dir/secret.txt", "link_file", "sub/../../outside/secret.txt"):
        with pytest.raises(ValueError):
            diffs.validate_path(tree, rel)


RAW = {"ok": True, "base": "a" * 40, "head": "b" * 40, "branch": "atlas/1/w", "ahead": 1,
       "commits": [{"sha": "b" * 40, "author": "ATLAS worker", "time": "1700000000", "subject": "fix: use Bearer abcdefghijklmnop1234"}],
       "files": [
           {"path": "src/app.py", "status": "M", "staged": False, "unstaged": True, "additions": 2, "deletions": 1, "binary": False, "blob": "1" * 40},
           {"path": "c.txt", "status": "A", "staged": True, "unstaged": False, "additions": 1, "deletions": 0, "binary": False, "blob": "2" * 40},
           {"path": "b.txt", "status": "D", "staged": True, "unstaged": False, "additions": 0, "deletions": 1, "binary": False, "blob": None},
           {"path": "new.txt", "old_path": "old.txt", "status": "R", "staged": True, "unstaged": False, "additions": 0, "deletions": 0, "binary": False, "blob": "3" * 40},
           {"path": "bin.dat", "status": "M", "staged": False, "unstaged": True, "additions": None, "deletions": None, "binary": True, "blob": "4" * 40},
       ], "untracked": ["u.txt"], "untracked_blobs": {"u.txt": "5" * 40}, "dropped_unsafe_paths": 0}


def fresh():
    import copy
    return copy.deepcopy(RAW)


def test_normalize_shape_lists_and_statuses():
    n = diffs.normalize(fresh())
    assert [f["path"] for f in n["files"]] == ["b.txt", "bin.dat", "c.txt", "new.txt", "src/app.py"]
    st = {f["path"]: f["status"] for f in n["files"]}
    assert st == {"b.txt": "D", "bin.dat": "M", "c.txt": "A", "new.txt": "R", "src/app.py": "M"}
    assert n["staged"] == ["b.txt", "c.txt", "new.txt"] and n["unstaged"] == ["bin.dat", "src/app.py"]
    assert n["untracked"] == ["u.txt"] and n["ahead"] == 1 and n["base"] == "a" * 40
    assert [f for f in n["files"] if f["path"] == "new.txt"][0]["old_path"] == "old.txt"
    assert [f for f in n["files"] if f["path"] == "bin.dat"][0]["binary"] is True
    assert "abcdefghijklmnop1234" not in n["commits"][0]["subject"] and "[redacted]" in n["commits"][0]["subject"]


def test_normalize_drops_and_counts_unsafe_paths():
    raw = fresh()
    raw["files"] += [{"path": "../../etc/passwd", "status": "M", "staged": False, "unstaged": True, "additions": 1, "deletions": 0, "binary": False},
                     {"path": ".git/config", "status": "M", "staged": False, "unstaged": True, "additions": 1, "deletions": 0, "binary": False},
                     {"path": "ok.txt", "old_path": "/abs/old", "status": "R", "staged": True, "unstaged": False, "additions": 0, "deletions": 0, "binary": False}]
    raw["untracked"] += ["a\\b", "x/../../y"]
    n = diffs.normalize(raw)
    paths = [f["path"] for f in n["files"]] + n["untracked"]
    assert all(".." not in p and ".git" not in p.split("/") and "\\" not in p for p in paths)
    assert n["dropped_unsafe_paths"] == 5 and "ok.txt" not in paths


def test_digest_is_stable_and_changes_only_on_real_changes():
    base = diffs.normalize(fresh())["digest"]
    shuffled = fresh()
    shuffled["files"].reverse()
    assert diffs.normalize(shuffled)["digest"] == base                       # order does not matter
    later = fresh()
    later["commits"][0]["time"] = "1800000000"
    later["commits"][0]["author"] = "someone else"
    assert diffs.normalize(later)["digest"] == base                          # commit metadata does not matter
    for mutate in (lambda r: r["files"][0].update(blob="9" * 40),            # same counts, different content
                   lambda r: r["files"][0].update(additions=3),
                   lambda r: r["files"][0].update(status="D"),
                   lambda r: r.update(head="c" * 40),
                   lambda r: r["untracked_blobs"].update(u_txt="1") or r["untracked"].append("u_txt"),
                   lambda r: r["untracked_blobs"].update({"u.txt": "6" * 40})):
        changed = fresh()
        mutate(changed)
        assert diffs.normalize(changed)["digest"] != base


def test_untracked_contents_are_passed_through_redacted():
    raw = fresh()
    raw["untracked_contents"] = {"u.txt": {"text": "key sk-abcdefghijklmnopqrstu\n"}, "z.bin": {"omitted": "binary"}}
    raw["untracked"].append("z.bin")
    n = diffs.normalize(raw)
    assert n["untracked_contents"]["u.txt"] == {"text": "key sk-[redacted]\n"} and n["untracked_contents"]["z.bin"] == {"omitted": "binary"}
