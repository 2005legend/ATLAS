"""Normalisation and path safety for `dsh-ctl diff-json` output.

Git is the authority (dsh-ctl runs it as dsh-runner); this module never runs Git or reads a worktree. It
validates every path Git reported, shapes the result for VM 1 (spec 6.4) and computes a change digest so the
poller only emits an event when something really changed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import logs

SHA = re.compile(r"^[0-9a-f]{7,64}$")
STATUS = {"M", "A", "D", "R", "C", "T", "U"}


def validate_rel(rel: str) -> str:
    """A repository-relative path that is safe to hand to dsh-ctl or to show: not empty, not absolute, no `..`,
    no NUL / newline / backslash, no `.git` component. Returns the path unchanged, or raises ValueError."""
    if not isinstance(rel, str) or not rel or len(rel) > 400:
        raise ValueError("empty or oversized path")
    if "\0" in rel or "\n" in rel or "\\" in rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise ValueError("forbidden character or absolute path")
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts[:-1]) or parts[-1] in ("", ".", ".."):
        raise ValueError("empty, dot or parent component")
    if ".git" in parts:
        raise ValueError(".git is never reachable")
    return rel


def validate_path(root: Path, rel: str) -> Path:
    """validate_rel plus realpath containment under `root` (symlink escapes rejected). Only usable where the
    caller can see the tree; on VM 2 the same containment check is done by dsh-ctl as dsh-runner."""
    validate_rel(rel)
    real_root = os.path.realpath(root)
    target = os.path.realpath(os.path.join(real_root, rel))
    if os.path.commonpath([real_root, target]) != real_root or target == real_root:
        raise ValueError("path resolves outside the tree")
    return Path(target)


def _digest(head: str, files: list[dict], untracked: dict) -> str:
    rows = sorted((f["path"], f.get("old_path") or "", f["status"], f["additions"], f["deletions"], f.get("blob") or "")
                  for f in files)
    payload = {"head": head, "files": rows, "untracked": sorted(untracked.items())}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def normalize(raw: dict) -> dict:
    """dsh-ctl diff-json dict -> spec 6.4 shape. Unsafe paths are dropped and counted, never returned."""
    dropped = int(raw.get("dropped_unsafe_paths") or 0)
    files = []
    for f in raw.get("files", []):
        try:
            path = validate_rel(f["path"])
            old = validate_rel(f["old_path"]) if f.get("old_path") else None
        except (ValueError, KeyError, TypeError):
            dropped += 1
            continue
        status = f.get("status") if f.get("status") in STATUS else "M"
        rec = {"path": path, "status": status, "staged": bool(f.get("staged")), "unstaged": bool(f.get("unstaged")),
               "additions": f.get("additions"), "deletions": f.get("deletions"), "binary": bool(f.get("binary")),
               "blob": f.get("blob")}
        if old:
            rec["old_path"] = old
        files.append(rec)
    files.sort(key=lambda r: r["path"])
    untracked_blobs = {}
    for p in raw.get("untracked", []):
        try:
            untracked_blobs[validate_rel(p)] = (raw.get("untracked_blobs") or {}).get(p)
        except ValueError:
            dropped += 1
    commits = [{"sha": c["sha"], "author": c.get("author", ""), "time": c.get("time", ""),
                "subject": logs.redact_basic(str(c.get("subject", ""))[:300].encode()).decode("utf-8", "replace")}
               for c in raw.get("commits", []) if isinstance(c, dict) and SHA.match(str(c.get("sha", "")))]
    out = {"base": raw.get("base"), "head": raw.get("head"), "branch": raw.get("branch"),
           "ahead": int(raw.get("ahead") or 0),
           "staged": [f["path"] for f in files if f["staged"]], "unstaged": [f["path"] for f in files if f["unstaged"]],
           "untracked": sorted(untracked_blobs), "files": files, "commits": commits,
           "digest": _digest(str(raw.get("head")), files, untracked_blobs), "dropped_unsafe_paths": dropped}
    if "untracked_contents" in raw:
        contents = {}
        for p, c in raw["untracked_contents"].items():
            if p in untracked_blobs:
                contents[p] = ({"text": logs.redact_basic(c["text"].encode()).decode("utf-8", "replace")}
                               if "text" in c else {"omitted": c.get("omitted", "unknown")})
        out["untracked_contents"] = contents
    return out
