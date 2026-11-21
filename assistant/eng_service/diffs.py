"""Presentation-only diff aggregation on VM 1.

The bridge owns every Git fact (one call per job, one workspace per call). This module adds
attribution, builds the session view, and computes a digest so the poller emits `diff.updated`
only when something really changed. It never merges Git state.
"""
from __future__ import annotations

import hashlib
import json

import bridge_client

UNAVAILABLE = "workspace_unavailable"
INDEX_LOCKED = "index_locked"


def digest(view: dict) -> str:
    files = sorted((str(f.get("path")), str(f.get("old_path") or ""), str(f.get("status") or "M"),
                    f.get("additions"), f.get("deletions"), bool(f.get("binary")))
                   for f in (view.get("files") or []))
    payload = {"head": view.get("head"), "files": files,
               "untracked": sorted(str(p) for p in (view.get("untracked") or []))}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def execution_diff(bridge: bridge_client.BridgeClient, execution, include_untracked: bool = False) -> dict:
    view = bridge.diff(execution["job_id"], include_untracked=include_untracked)
    out = dict(view)
    out.update({"execution_id": execution["id"], "task_id": execution["task_id"],
                "worker": execution["job_id"], "role": execution["role"],
                "base_branch": execution["base_branch"]})
    out["digest"] = digest(view)
    return out


def _unavailable(execution, detail: str) -> dict:
    return {"execution_id": execution["id"], "task_id": execution["task_id"],
            "worker": execution["job_id"], "role": execution["role"],
            "available": False, "error": detail}


def session_diff(c, bridge: bridge_client.BridgeClient, session_id: int,
                 include_untracked: bool = False) -> dict:
    rows = [dict(r) for r in c.execute(
        "SELECT * FROM executions WHERE session_id=? AND state!='lost' ORDER BY id", (session_id,))]
    workers: list[dict] = []
    files_by_path: dict[str, list[dict]] = {}
    for execution in rows:
        try:
            item = execution_diff(bridge, execution, include_untracked=include_untracked)
        except bridge_client.BridgeConflict as exc:
            if str(exc.detail) == INDEX_LOCKED:
                raise  # transient for the whole view: report honestly instead of mixing a partial merge
            workers.append(_unavailable(execution, str(exc.detail)))
            continue
        except bridge_client.BridgeNotFound:
            workers.append(_unavailable(execution, UNAVAILABLE))
            continue
        workers.append(item)
        for f in item.get("files") or []:
            files_by_path.setdefault(f["path"], []).append({
                "worker": item["worker"], "status": f.get("status") or "M",
                "additions": f.get("additions"), "deletions": f.get("deletions"),
                "binary": bool(f.get("binary")), "old_path": f.get("old_path")})
        if include_untracked:
            for path in item.get("untracked") or []:
                files_by_path.setdefault(path, []).append({
                    "worker": item["worker"], "status": "U", "additions": None,
                    "deletions": None, "binary": False, "old_path": None})

    conflicts = sorted(path for path, hits in files_by_path.items()
                       if len({h["worker"] for h in hits}) > 1)
    return {"session_id": session_id, "include_untracked": include_untracked, "workers": workers,
            "combined": {"files_by_path": files_by_path, "conflicts": conflicts,
                         "counts": {"paths": len(files_by_path), "conflicts": len(conflicts)}}}
