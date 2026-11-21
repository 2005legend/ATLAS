"""Glue between the bridge and `dsh-ctl` for engineering workspaces: inbox files and JSON command results.

The bridge never runs Git in a workspace; it writes the (validated) request into inbox/<job>/ and calls the
root-owned dsh-ctl, which re-validates everything and does the work as dsh-runner.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

PROMPT_SUFFIX = ("\n\nWork only inside the current directory: it is a Git worktree on its own branch. "
                 "Commit your work to the current branch; never push, and do not touch other branches. "
                 "When done, summarise what you changed and the exact output of any tests you ran.")


def run_json(ctl_fn: Callable, *args: str, timeout: float | None = None) -> tuple[int, dict]:
    """Run a dsh-ctl subcommand that prints one JSON object; returns (exit code, parsed dict or {}).
    On a timeout returns (124, {})."""
    try:
        r = ctl_fn(*args, **({"timeout": timeout} if timeout else {}))
    except subprocess.TimeoutExpired:
        return 124, {}
    lines = [ln for ln in (r.stdout or "").strip().splitlines() if ln.strip()]
    try:
        data = json.loads(lines[-1]) if lines else {}
    except ValueError:
        data = {}
    return r.returncode, data if isinstance(data, dict) else {}


def write_inbox(root: Path, job: str, spec: dict, prompt: str) -> Path:
    """inbox/<job>/{workspace.json,prompt.txt}; refuses to reuse an existing inbox directory."""
    inbox = root / "inbox" / job
    inbox.mkdir(mode=0o700, parents=True, exist_ok=False)
    (inbox / "workspace.json").write_text(json.dumps(spec, indent=1))
    (inbox / "prompt.txt").write_text(prompt + PROMPT_SUFFIX)
    return inbox


def clean_inbox(root: Path, job: str) -> None:
    shutil.rmtree(root / "inbox" / job, ignore_errors=True)


def workspace_dir(root: Path, job: str) -> Path:
    return root / "workspaces" / job


def workspace_exists(root: Path, job: str) -> bool:
    p = workspace_dir(root, job)
    return p.exists() or os.path.islink(p)
