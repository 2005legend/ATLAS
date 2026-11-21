"""Durable execution artifacts on VM 1.

The bridge only ever produces `patch`, `untracked` and `manifest`; anything else is ignored.
Every file is downloaded to a temp name inside its final directory and renamed, its sha256 and
length are checked against what the bridge listed, and a row is inserted only after the file is
durable. A failure is recorded as an `artifact.error` event and never changes execution state.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import bridge_client

NAME_BY_KIND = {"patch": "changes.diff", "untracked": "untracked.tar", "manifest": "manifest.json"}
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_EXECUTION_BYTES = 500 * 1024 * 1024


def _app():
    import app  # lazy: app imports this package's router at startup
    return app


def default_root() -> Path:
    return Path(_app().ROOT) / "artifacts"


def _row_dict(row) -> dict:
    out = dict(row)
    out["meta"] = json.loads(out.get("meta") or "{}")
    out["truncated"] = bool(out["meta"].get("truncated"))
    return out


def list_artifacts(c, execution_id: int) -> list[dict]:
    rows = c.execute("SELECT * FROM engineering_artifacts WHERE execution_id=? ORDER BY id",
                     (execution_id,)).fetchall()
    return [_row_dict(r) for r in rows]


def store_artifacts(c, execution, bridge: bridge_client.BridgeClient, root: Path | None = None) -> list[dict]:
    """Fetch every artifact the bridge lists for this execution. Idempotent per (execution, kind)."""
    root = Path(root) if root is not None else default_root()
    eid, sid = execution["id"], execution["session_id"]
    existing = {r["kind"]: r for r in
                c.execute("SELECT * FROM engineering_artifacts WHERE execution_id=?", (eid,))}
    budget = sum(r["bytes"] for r in existing.values() if not _row_dict(r)["truncated"])
    out: list[dict] = []
    try:
        listing = bridge.artifacts(execution["job_id"]).get("artifacts") or []
    except bridge_client.BridgeError as exc:
        _emit_error(c, execution, None, exc)
        return [_row_dict(r) for r in existing.values()]

    seen: set[str] = set()
    for entry in listing:
        kind = entry.get("kind")
        if kind not in NAME_BY_KIND or kind in seen:
            continue
        seen.add(kind)
        if kind in existing:
            out.append(_row_dict(existing[kind]))
            continue
        name = NAME_BY_KIND[kind]
        declared = int(entry.get("bytes") or 0)
        declared_sha = entry.get("sha256") or ""
        if declared > MAX_FILE_BYTES or budget + declared > MAX_EXECUTION_BYTES:
            reason = "file_too_large" if declared > MAX_FILE_BYTES else "execution_budget"
            row = _insert(c, execution, kind, name, "", declared, declared_sha,
                          {"truncated": True, "reason": reason})
            out.append(row)
            _emit_stored(c, execution, row, truncated=True)
            continue

        rel = f"{sid}/{eid}/{name}"
        dest = root / rel
        try:
            got = bridge.download(execution["job_id"], kind, dest)
        except (bridge_client.BridgeError, OSError) as exc:
            dest.unlink(missing_ok=True)
            _emit_error(c, execution, kind, exc)
            continue

        actual_sha = str(got.get("sha256") or "")
        actual_bytes = int(got.get("bytes") or 0)
        if (declared_sha and actual_sha != declared_sha) or (declared and actual_bytes != declared):
            dest.unlink(missing_ok=True)
            _emit_error(c, execution, kind,
                        bridge_client.BridgeIntegrityError(
                            200, f"artifact {kind}: expected {declared} bytes/{declared_sha or '?'},"
                                 f" got {actual_bytes} bytes/{actual_sha or '?'}"))
            continue

        row = _insert(c, execution, kind, name, rel, actual_bytes, actual_sha,
                      {"truncated": False, "mime": entry.get("mime")})
        budget += actual_bytes
        out.append(row)
        _emit_stored(c, execution, row, truncated=False)
    return out


def _insert(c, execution, kind: str, name: str, rel_path: str, nbytes: int, sha256: str, meta: dict) -> dict:
    now = _app().now_iso()
    aid = c.execute(
        "INSERT INTO engineering_artifacts (session_id, task_id, execution_id, kind, name, rel_path,"
        " bytes, sha256, meta, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (execution["session_id"], execution["task_id"], execution["id"], kind, name, rel_path,
         nbytes, sha256, json.dumps(meta, sort_keys=True), now)).lastrowid
    return _row_dict(c.execute("SELECT * FROM engineering_artifacts WHERE id=?", (aid,)).fetchone())


def _emit_stored(c, execution, row: dict, truncated: bool) -> None:
    _app().add_event(c, execution["session_id"], "artifact.stored", "atlas-eng",
                     {"artifact_id": row["id"], "execution_id": execution["id"],
                      "task_id": execution["task_id"], "kind": row["kind"],
                      "bytes": row["bytes"], "sha256": row["sha256"], "truncated": truncated})


def _emit_error(c, execution, kind: Any, exc: BaseException) -> None:
    _app().add_event(c, execution["session_id"], "artifact.error", "atlas-eng",
                     {"execution_id": execution["id"], "task_id": execution["task_id"],
                      "kind": kind, "error": str(exc)[:500]})


def artifact_path(c, artifact_id: int, root: Path | None = None) -> Path:
    """Resolve a stored artifact, refusing rows that point outside the artifacts root."""
    row = c.execute("SELECT * FROM engineering_artifacts WHERE id=?", (artifact_id,)).fetchone()
    if row is None or not row["rel_path"] or _row_dict(row)["truncated"]:
        raise ValueError(f"artifact {artifact_id} has no stored file")
    base = os.path.realpath(Path(root) if root is not None else default_root())
    target = os.path.realpath(os.path.join(base, row["rel_path"]))
    if os.path.commonpath([base, target]) != base or target == base:
        raise ValueError("artifact path resolves outside the artifacts root")
    return Path(target)
