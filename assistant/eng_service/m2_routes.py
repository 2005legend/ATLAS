"""M2 HTTP routes: execute a task, read executions, per-worker and session diffs.

The router is mounted by app.py at import time; the bridge client is looked up on the app module
at request time so tests (and startup) can inject it.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse

import app as eng
import artifacts
import bridge_client
import diffs
import executions

router = APIRouter(dependencies=[Depends(eng.auth)])


def _client() -> bridge_client.BridgeClient:
    client = getattr(eng, "_bridge", None)
    if client is None:
        raise HTTPException(503, "bridge is not configured")
    return client


def _bridge_error(exc: bridge_client.BridgeError) -> HTTPException:
    if isinstance(exc, bridge_client.BridgeConflict):
        return HTTPException(409, str(exc.detail))
    if isinstance(exc, bridge_client.BridgeNotFound):
        return HTTPException(409, diffs.UNAVAILABLE)
    if isinstance(exc, bridge_client.BridgeUnavailable):
        return HTTPException(503, "bridge unavailable")
    return HTTPException(502, str(exc.detail))


@router.post("/tasks/{tid}/execute", status_code=201)
def execute_task(tid: int) -> dict:
    with eng.tx() as c:
        execution = executions.start_execution(c, tid)
        return {"task": eng.task_out(eng.get_task_row(c, tid), c), "execution": dict(execution)}


@router.get("/executions/{eid}")
def get_execution(eid: int) -> dict:
    with eng.read() as c:
        try:
            return dict(executions.get_execution(c, eid))
        except ValueError:
            raise HTTPException(404, f"execution {eid} not found")


@router.get("/sessions/{sid}/executions")
def list_executions(sid: int) -> dict:
    with eng.read() as c:
        eng.get_session_row(c, sid)
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM executions WHERE session_id=? ORDER BY id", (sid,))]
        counts = {r[0]: r[1] for r in c.execute(
            "SELECT state, COUNT(*) FROM executions WHERE session_id=? GROUP BY state", (sid,))}
    return {"count": len(rows), "executions": rows, "counts": counts}


@router.get("/executions/{eid}/diff")
def execution_diff(eid: int, include_untracked: int = Query(0, ge=0, le=1)) -> dict:
    with eng.read() as c:
        try:
            execution = dict(executions.get_execution(c, eid))
        except ValueError:
            raise HTTPException(404, f"execution {eid} not found")
    try:
        return diffs.execution_diff(_client(), execution, bool(include_untracked))
    except bridge_client.BridgeError as exc:
        raise _bridge_error(exc)


@router.get("/sessions/{sid}/diff")
def session_diff(sid: int, include_untracked: int = Query(0, ge=0, le=1)) -> dict:
    with eng.read() as c:
        eng.get_session_row(c, sid)
        try:
            return diffs.session_diff(c, _client(), sid, bool(include_untracked))
        except bridge_client.BridgeError as exc:
            raise _bridge_error(exc)


@router.get("/executions/{eid}/artifacts")
def list_artifacts(eid: int) -> dict:
    with eng.read() as c:
        try:
            executions.get_execution(c, eid)
        except ValueError:
            raise HTTPException(404, f"execution {eid} not found")
        return {"execution_id": eid, "artifacts": artifacts.list_artifacts(c, eid)}


@router.get("/artifacts/{aid}")
def download_artifact(aid: int) -> FileResponse:
    with eng.read() as c:
        try:
            path = artifacts.artifact_path(c, aid)
        except ValueError:
            raise HTTPException(404, f"artifact {aid} not found")
        row = c.execute("SELECT * FROM engineering_artifacts WHERE id=?", (aid,)).fetchone()
    if not path.is_file():
        raise HTTPException(404, f"artifact {aid} file is missing")
    return FileResponse(path, media_type="application/octet-stream", filename=row["name"],
                        headers={"X-Content-SHA256": row["sha256"], "Cache-Control": "no-store"})
