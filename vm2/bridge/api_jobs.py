"""`/jobs*` router for engineering jobs (bearer auth, VM 1 only, same port as the legacy API).

FastAPI only validates and delegates: scheduling lives in jobs.Scheduler, Git and sandboxes in dsh-ctl.
Handlers are plain `def`, so FastAPI runs them in its threadpool (file/sqlite/subprocess I/O never blocks the loop).
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import time
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

import diffs
import jobs
import logs
import workspaces

READ_TIMEOUT_S = 20
MAX_FILE_BYTES = 200_000
REF =re.compile(r"^(?!-)(?!.*\.\.)(?!.*//)[A-Za-z0-9._/\-]{1,200}(?<![./])$")
SHA = re.compile(r"^[0-9a-f]{7,40}$")
MAX_ARTIFACT = 200 * 1024 * 1024
ARTIFACTS = {"patch": ("changes.diff", "text/x-diff"), "untracked": ("untracked.tar", "application/x-tar"),
             "manifest": ("manifest.json", "application/json")}


class JobIn(BaseModel):
    task_id: int | str
    attempt: int = Field(ge=1, le=1000)
    session_id: int | str | None = None
    repo_key: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,40}$")
    base_branch: str
    base_commit: str | None = None
    branch: str
    prompt: str = Field(min_length=3, max_length=32000)
    timeout_s: int = Field(default=1800, ge=30, le=7200)
    input_files: dict[str, str] = Field(default_factory=dict)

    @field_validator("base_branch", "branch")
    @classmethod
    def _ref(cls, v: str) -> str:
        if not REF.match(v) or v.endswith(".lock"):
            raise ValueError("invalid branch name")
        return v

    @field_validator("base_commit")
    @classmethod
    def _sha(cls, v: str | None) -> str | None:
        if v is not None and not SHA.match(v):
            raise ValueError("base_commit must be a hex SHA")
        return v

    @field_validator("input_files")
    @classmethod
    def _files(cls, v: dict) -> dict:
        if v:
            raise ValueError("input_files are not supported for repository workspaces; the code comes from the repo")
        return v


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_router(sched: jobs.Scheduler, auth: Callable, root: Path, ctl_fn: Callable,
                 rate_limit: Callable | None = None) -> APIRouter:
    router = APIRouter(dependencies=[Depends(auth)])

    def existing(job_id: str) -> dict:
        if not logs.JOB_RE.match(job_id):
            raise HTTPException(404, "job not found")
        try:
            return sched.job_view(job_id)
        except jobs.JobError as e:
            raise HTTPException(e.status, e.detail)

    @router.post("/jobs")
    def create_job(body: JobIn) -> JSONResponse:
        if rate_limit is not None and not _is_duplicate(body):
            rate_limit()
        try:
            view = sched.submit(body.model_dump())
        except jobs.JobError as e:
            raise HTTPException(e.status, e.detail)
        return JSONResponse(view, status_code=200 if view["duplicate"] else 201)

    def _is_duplicate(body: JobIn) -> bool:
        try:
            return sched.job_view(jobs.job_id_for(body.task_id, body.attempt)) is not None
        except jobs.JobError:
            return False

    @router.get("/jobs/{job_id}")
    def get_job(job_id: str) -> dict:
        return existing(job_id)

    @router.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict:
        existing(job_id)
        try:
            return sched.cancel(job_id)
        except jobs.JobError as e:
            raise HTTPException(e.status, e.detail)

    @router.get("/jobs/{job_id}/logs")
    def job_logs(job_id: str, stdout_after: int = Query(0, ge=0), stderr_after: int = Query(0, ge=0),
                 limit: int = Query(logs.MAX_CHUNK, ge=1, le=logs.MAX_CHUNK)) -> dict:
        existing(job_id)
        return {"job_id": job_id, "stdout": logs.read_stream(root, job_id, "stdout", stdout_after, limit),
                "stderr": logs.read_stream(root, job_id, "stderr", stderr_after, limit)}

    @router.get("/jobs/{job_id}/verify")
    def verify(job_id: str) -> dict:
        existing(job_id)
        rc, data = workspaces.run_json(ctl_fn, "workspace-verify", job_id)
        return {"job_id": job_id, "exit_code": rc, **data}

    @router.get("/jobs/{job_id}/diff")
    def job_diff(job_id: str, include_untracked: int = Query(0, ge=0, le=1)) -> dict:
        existing(job_id)
        args = ["diff-json", job_id] + (["--untracked"] if include_untracked else [])
        for attempt in (0, 1):  # a transient index lock is retried once, then reported honestly
            rc, data = workspaces.run_json(ctl_fn, *args, timeout=READ_TIMEOUT_S)
            if rc == 9 and attempt == 0:
                time.sleep(0.15)
                continue
            break
        if rc == 9:
            raise HTTPException(409, "index_locked")
        if rc == 124:
            raise HTTPException(504, "diff timed out")
        if rc == 10 or data.get("error") == "workspace_missing":
            raise HTTPException(409, "workspace_unavailable")
        if rc != 0 or not data.get("ok"):
            raise HTTPException(502, data.get("error") or "diff failed")
        return {"job_id": job_id, "stale": False, **diffs.normalize(data)}

    @router.get("/jobs/{job_id}/files")
    def job_files(job_id: str, path: str | None = Query(None, max_length=400)) -> dict:
        existing(job_id)
        if path is None:
            rc, data = workspaces.run_json(ctl_fn, "files-json", job_id, timeout=READ_TIMEOUT_S)
            if rc == 124:
                raise HTTPException(504, "listing timed out")
            if rc != 0 or not data.get("ok"):
                raise HTTPException(502, data.get("error") or "listing failed")
            return {k: v for k, v in data.items() if k != "ok"}
        try:
            rel = diffs.validate_rel(path)
        except ValueError:
            raise HTTPException(400, "invalid path")
        try:
            r = ctl_fn("file-read", job_id, rel, text=False, timeout=READ_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "read timed out")
        if r.returncode in (2, 4):
            raise HTTPException(400, "invalid path")
        if r.returncode == 3:
            raise HTTPException(404, "file not found")
        if r.returncode != 0:
            raise HTTPException(502, "read failed")
        data = r.stdout or b""
        truncated = len(data) > MAX_FILE_BYTES
        data = data[:MAX_FILE_BYTES]
        try:
            text = logs.redact_basic(data).decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(415, "binary file; only UTF-8 text can be read")
        return {"job_id": job_id, "path": rel, "bytes": len(data), "truncated": truncated, "content": text}

    def artifact_rows(job_id: str) -> list[dict]:
        out = []
        for kind, (name, mime) in ARTIFACTS.items():
            p = root / "snapshots" / job_id / name
            if p.is_file() and not p.is_symlink():
                size = p.stat().st_size
                out.append({"kind": kind, "name": name, "bytes": size, "mime": mime,
                            "sha256": _sha256(p) if size <= MAX_ARTIFACT else None})
        return out

    @router.get("/jobs/{job_id}/artifacts")
    def list_artifacts(job_id: str) -> dict:
        existing(job_id)
        return {"job_id": job_id, "artifacts": artifact_rows(job_id)}

    @router.get("/jobs/{job_id}/artifacts/{kind}")
    def get_artifact(job_id: str, kind: str):
        existing(job_id)
        if kind not in ARTIFACTS:
            raise HTTPException(404, "unknown artifact kind")
        name, mime = ARTIFACTS[kind]
        p = root / "snapshots" / job_id / name
        if not p.is_file() or p.is_symlink():
            raise HTTPException(404, "artifact not available")
        if p.stat().st_size > MAX_ARTIFACT:
            raise HTTPException(413, "artifact larger than 200 MB")
        return FileResponse(p, media_type=mime, filename=name,
                            headers={"X-Content-SHA256": _sha256(p), "Cache-Control": "no-store"})

    return router
