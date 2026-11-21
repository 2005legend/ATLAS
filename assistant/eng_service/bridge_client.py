"""Typed client for the VM 2 bridge `/jobs` API.

Only the bridge is allowed to talk to DSH; VM 1 talks to the bridge with a bearer token read from a
file. Every method that is safe to repeat (all reads, cancel, and submit keyed by a deterministic
task/attempt pair) retries connection errors and 5xx/429 responses. Nothing here interprets job
state: `executions.py` owns the mapping to M1 task state.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any, Mapping

import httpx

DEFAULT_TOKEN_FILE = Path("/data/eng/bridge-token")
DEFAULT_TIMEOUT = 10.0
DEFAULT_RETRIES = 3
RETRY_STATUS = {429, 500, 502, 503, 504}
JOB_RE = re.compile(r"^eng-[0-9a-f]{12,64}$")
ARTIFACT_KINDS = ("patch", "untracked", "manifest")
MAX_BACKOFF = 2.0


class BridgeError(Exception):
    """Non-retryable bridge response (or a local integrity failure)."""

    def __init__(self, status: int, detail: Any):
        super().__init__(f"bridge error {status}: {detail}")
        self.status = status
        self.detail = detail


class BridgeUnavailable(BridgeError):
    """Connection failure or a retryable status that never recovered."""


class BridgeAuthError(BridgeUnavailable):
    """401/403: the bridge refused our credentials. That is a configuration problem to be fixed by an
    operator, never a verdict on the work, so callers treat it as an outage (back off, report, retry
    later) and must not fail an execution because of it. Retrying immediately cannot help."""


class BridgeConflict(BridgeError):
    """409: transient by contract (`index_locked`, `workspace_unavailable`) but reported honestly."""


class BridgeNotFound(BridgeError):
    """404: the bridge has no such job."""


class BridgeIntegrityError(BridgeError):
    """A downloaded artifact did not match its advertised sha256."""


def job_id_for(task_id: str | int, attempt: int) -> str:
    return "eng-" + hashlib.sha256(f"{task_id}:{attempt}".encode()).hexdigest()[:16]


def idem_key(task_id: str | int, attempt: int) -> str:
    return f"eng:{task_id}:{attempt}"


def _detail(response: httpx.Response) -> Any:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:300] or f"HTTP {response.status_code}"
    if isinstance(payload, dict):
        return payload.get("detail") or payload
    return payload


class BridgeClient:
    QUICK_TIMEOUT = 3.0  # budget of quick_status(): one attempt, short timeout (startup reconciliation)

    def __init__(self, base_url: str, token: str, timeout: float = DEFAULT_TIMEOUT,
                 retries: int = DEFAULT_RETRIES, backoff: float = 0.2):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.retries = max(1, int(retries))
        self.backoff = backoff
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout,
                                  headers={"Authorization": f"Bearer {token}"})

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "BridgeClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---------- plumbing ----------
    @staticmethod
    def _job(job_id: str) -> str:
        if not JOB_RE.match(job_id or ""):
            raise ValueError("invalid bridge job id")
        return job_id

    def _sleep(self, attempt: int) -> None:
        time.sleep(min(self.backoff * (2 ** attempt), MAX_BACKOFF))

    def _request(self, method: str, path: str, *, params: Mapping[str, Any] | None = None,
                 json_body: Any = None, retries: int | None = None,
                 timeout: float | None = None) -> httpx.Response:
        attempts = max(1, int(retries)) if retries else self.retries
        extra = {"timeout": timeout} if timeout else {}
        last: BridgeError | None = None
        for attempt in range(attempts):
            try:
                response = self._http.request(method, path, params=params, json=json_body, **extra)
            except httpx.HTTPError as exc:
                last = BridgeUnavailable(0, f"{type(exc).__name__}: {exc}")
            else:
                if response.status_code in (200, 201):
                    return response
                detail = _detail(response)
                if response.status_code in RETRY_STATUS:
                    last = BridgeUnavailable(response.status_code, detail)
                elif response.status_code in (401, 403):
                    raise BridgeAuthError(response.status_code, f"credentials rejected: {detail}")
                elif response.status_code == 404:
                    raise BridgeNotFound(404, detail)
                elif response.status_code == 409:
                    raise BridgeConflict(409, detail)
                else:
                    raise BridgeError(response.status_code, detail)
            if attempt + 1 < attempts:
                self._sleep(attempt)
        raise last or BridgeUnavailable(0, "bridge request failed")

    # ---------- jobs ----------
    def submit(self, spec: Mapping[str, Any]) -> dict:
        if spec.get("input_files"):
            raise ValueError("input_files are not supported for repository workspaces")
        keys = ("task_id", "attempt", "session_id", "repo_key", "base_branch", "base_commit",
                "branch", "prompt", "timeout_s")
        body = {k: spec[k] for k in keys if spec.get(k) is not None}
        return self._request("POST", "/jobs", json_body=body).json()

    def status(self, job_id: str) -> dict:
        return self._request("GET", f"/jobs/{self._job(job_id)}").json()

    def quick_status(self, job_id: str) -> dict:
        """One attempt with a short timeout. Startup reconciliation uses it so that an unreachable bridge
        costs seconds, not retries x timeout per execution."""
        return self._request("GET", f"/jobs/{self._job(job_id)}", retries=1, timeout=self.QUICK_TIMEOUT).json()

    def cancel(self, job_id: str) -> dict:
        return self._request("POST", f"/jobs/{self._job(job_id)}/cancel").json()

    def logs(self, job_id: str, stdout_after: int = 0, stderr_after: int = 0,
             limit: int = 65536) -> dict:
        params = {"stdout_after": int(stdout_after), "stderr_after": int(stderr_after),
                  "limit": int(limit)}
        return self._request("GET", f"/jobs/{self._job(job_id)}/logs", params=params).json()

    def verify(self, job_id: str) -> dict:
        return self._request("GET", f"/jobs/{self._job(job_id)}/verify").json()

    def diff(self, job_id: str, include_untracked: bool = False) -> dict:
        params = {"include_untracked": 1 if include_untracked else 0}
        return self._request("GET", f"/jobs/{self._job(job_id)}/diff", params=params).json()

    def artifacts(self, job_id: str) -> dict:
        return self._request("GET", f"/jobs/{self._job(job_id)}/artifacts").json()

    def download(self, job_id: str, kind: str, dest: str | Path) -> dict:
        job = self._job(job_id)
        if kind not in ARTIFACT_KINDS:
            raise ValueError(f"unknown artifact kind: {kind}")
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        last: BridgeError | None = None
        for attempt in range(self.retries):
            try:
                with self._http.stream("GET", f"/jobs/{job}/artifacts/{kind}") as response:
                    if response.status_code == 200:
                        digest, size = hashlib.sha256(), 0
                        with open(part, "wb") as out:
                            for chunk in response.iter_bytes(1 << 16):
                                out.write(chunk)
                                digest.update(chunk)
                                size += len(chunk)
                        actual = digest.hexdigest()
                        expected = response.headers.get("X-Content-SHA256", "")
                        if expected and expected != actual:
                            part.unlink(missing_ok=True)
                            raise BridgeIntegrityError(200, f"sha256 mismatch: expected {expected}, got {actual}")
                        os.replace(part, dest)
                        return {"path": str(dest), "bytes": size, "sha256": actual}
                    response.read()  # a streamed error body must be read before it can be parsed
                    detail = _detail(response)
                    if response.status_code in RETRY_STATUS:
                        last = BridgeUnavailable(response.status_code, detail)
                    elif response.status_code in (401, 403):
                        raise BridgeAuthError(response.status_code, f"credentials rejected: {detail}")
                    elif response.status_code == 404:
                        raise BridgeNotFound(404, detail)
                    else:
                        raise BridgeError(response.status_code, detail)
            except httpx.HTTPError as exc:
                part.unlink(missing_ok=True)
                last = BridgeUnavailable(0, f"{type(exc).__name__}: {exc}")
            if attempt + 1 < self.retries:
                self._sleep(attempt)
        raise last or BridgeUnavailable(0, "artifact download failed")


def configured(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return bool((env.get("ENG_BRIDGE_URL") or "").strip())


def client_from_env(environ: Mapping[str, str] | None = None) -> BridgeClient:
    env = os.environ if environ is None else environ
    base_url = (env.get("ENG_BRIDGE_URL") or "").strip()
    if not base_url:
        raise BridgeUnavailable(0, "ENG_BRIDGE_URL is not configured")
    token_file = Path(env.get("ENG_BRIDGE_TOKEN_FILE") or DEFAULT_TOKEN_FILE)
    try:
        token = token_file.read_text().strip()
    except OSError as exc:
        raise BridgeUnavailable(0, f"cannot read bridge token {token_file}: {exc}") from exc
    if not token:
        raise BridgeUnavailable(0, f"bridge token file {token_file} is empty")
    return BridgeClient(base_url, token)
