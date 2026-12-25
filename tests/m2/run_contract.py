#!/usr/bin/env python3
"""M2 contract run: the VM 1 engineering code (BridgeClient + Poller + executions) against the REAL VM 2 bridge code.

The unit tests on each side use stubs, so they cannot catch a disagreement between the two. This runner starts
the actual bridge app (vm2/bridge) on a loopback port with a SCRIPTED dsh-ctl (no sudo, no systemd, no real jobs,
nothing on a real VM is touched), drives it with the actual VM 1 modules, and checks what crosses the boundary:

  A  happy path: submit, status, log streaming with bridge-side redaction, offsets, exit 0 -> review pending
  B  a job that finishes with 200 KB of unread output: every byte must reach VM 1 before the execution closes
  C  a wrong bridge token must not fail the work (it is an outage, not a verdict)
  D  a bridge that accepts connections but never answers must not stall startup reconciliation

Usage (any machine with:  pip install fastapi uvicorn httpx pytest):
    python tests/m2/run_contract.py [--python PATH]      # exits 0 only if every check passes

Everything lives in temp folders that are removed afterwards; the bridge port is chosen at random on 127.0.0.1.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BRIDGE_SRC = REPO / "vm2" / "bridge"
ENG_SRC = REPO / "assistant" / "eng_service"
TOKEN = "contract-token"


# ---------------------------------------------------------------- bridge side (runs in a subprocess)
def serve_bridge(root: Path, port: int) -> None:
    for d in ("bridge", "inbox", "jobs", "workspaces", "snapshots", "results", "logs", "marks"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "bridge" / "token").write_text(TOKEN + "\n")
    os.environ.update(DSH_BRIDGE_ROOT=str(root), BRIDGE_LEGACY_WORKER="0",
                      OLLAMA_URL="http://127.0.0.1:9", FREELLMAPI_URL="http://127.0.0.1:9")
    sys.path.insert(0, str(BRIDGE_SRC))
    import uvicorn

    import app as bridge
    from tests.test_diffs import RAW
    from tests.test_jobs import EXITED_OK, ScriptedCtl

    class MarkerCtl(ScriptedCtl):
        """The scripted dsh-ctl; a job finishes when the driver creates <root>/marks/<job>.done."""

        def __call__(self, *a, text=True, **kw):
            if a and a[0] == "status" and len(a) > 1:
                job = a[1]
                if (root / "marks" / f"{job}.done").exists() and self.status.get(job, {}).get("sub_state") == "running":
                    self.status[job] = dict(EXITED_OK)
            return super().__call__(*a, text=text, **kw)

    bridge.ctl = MarkerCtl(root)
    bridge.ctl.out["diff-json"] = (0, json.dumps(RAW))
    uvicorn.run(bridge.app, host="127.0.0.1", port=port, log_level="warning")


# ---------------------------------------------------------------- VM 1 side (the driver)
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_health(port: int, secs: float = 20.0) -> bool:
    end = time.time() + secs
    while time.time() < end:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=9) as r:   # on Windows a refused probe inside /health takes 2 s
                if r.status == 200:
                    return True
        except OSError:
            time.sleep(0.2)
    return False


def drive(broot: Path, eroot: Path, port: int) -> bool:
    (eroot / "token").write_text("t\n")
    os.environ["ENG_ROOT"] = str(eroot)
    sys.path.insert(0, str(ENG_SRC))
    import app as eng
    import bridge_client
    import executions
    import m2_schema
    import streaming

    eng.init_db()
    with eng.tx() as c:
        m2_schema.ensure_m2_schema(c)
    url = f"http://127.0.0.1:{port}"
    results: list[bool] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append(bool(ok))
        print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)

    def new_execution():
        ts = eng.now_iso()
        with eng.tx() as c:
            sid = c.execute("INSERT INTO sessions (title, repo, base_branch, created_at, updated_at) "
                            "VALUES ('s','atlas','main',?,?)", (ts, ts)).lastrowid
            tid = c.execute("INSERT INTO tasks (session_id, objective, timeout_s, state, created_at, updated_at) "
                            "VALUES (?,?,?,?,?,?)", (sid, "do the work", 600, "ready", ts, ts)).lastrowid
            return sid, tid, dict(executions.start_execution(c, tid))

    def row(table: str, id_: int) -> dict:
        with eng.read() as c:
            return dict(c.execute(f"SELECT * FROM {table} WHERE id=?", (id_,)).fetchone())

    def events(sid: int, etype: str | None = None) -> list[dict]:
        with eng.read() as c:
            rows = c.execute("SELECT * FROM events WHERE session_id=? ORDER BY seq", (sid,)).fetchall()
        out = [dict(r, payload=json.loads(r["payload"])) for r in rows]
        return [e for e in out if etype is None or e["type"] == etype]

    def wait_bridge(client, job: str, want: str, secs: float = 10.0) -> bool:
        end = time.time() + secs
        while time.time() < end:
            try:
                if client.status(job).get("state") == want:
                    return True
            except bridge_client.BridgeError:
                pass
            time.sleep(0.2)
        return False

    good = bridge_client.BridgeClient(url, TOKEN, timeout=5, retries=2)
    poller = streaming.Poller(good, interval=0.2, diff_interval=None)

    # A. the happy path across the real contract
    sid, tid, ex = new_execution()
    job = ex["job_id"]
    poller.poll_once()
    check("A1 the real bridge accepts the VM 1 job spec", wait_bridge(good, job, "running"), job)
    view = good.status(job)
    check("A2 the bridge job view has the fields the client relies on",
          {"state", "exit_code", "error", "workspace"} <= set(view), str(sorted(view)))
    (broot / "jobs" / job).mkdir(parents=True, exist_ok=True)
    (broot / "jobs" / job / "stdout.log").write_text("step 1\nAuthorization: Bearer abcdefghijklmnop1234\nstep 2\n")
    (broot / "jobs" / job / "stderr.log").write_text("warn\n")
    for _ in range(3):
        poller.poll_once()
        time.sleep(0.3)
    outs = events(sid, "execution.output")
    text = "".join(e["payload"]["text"] for e in outs if e["payload"]["stream"] == "stdout")
    check("A3 stdout is streamed into M1 events and the secret is redacted",
          "step 1" in text and "step 2" in text and "abcdefghijklmnop1234" not in text, repr(text[:60]))
    check("A4 stderr is a separate stream",
          any(e["payload"]["stream"] == "stderr" and "warn" in e["payload"]["text"] for e in outs))
    stored = row("executions", ex["id"])["stdout_offset"]
    check("A5 stored offsets equal the bytes the bridge read",
          stored == (broot / "jobs" / job / "stdout.log").stat().st_size, str(stored))
    (broot / "marks" / f"{job}.done").touch()
    wait_bridge(good, job, "completed")
    poller.poll_once()
    ex_row, task = row("executions", ex["id"]), row("tasks", tid)
    check("A6 exit 0: execution completed, task still running with review pending (not done)",
          ex_row["state"] == "completed" and task["state"] == "running" and task["review_state"] == "pending",
          f"{ex_row['state']}/{task['state']}/{task['review_state']}")
    art = good.artifacts(job)
    check("A7 the artifacts endpoint is understood by the client", isinstance(art, dict) and "artifacts" in art)

    # B. 200 KB of output still unread at the moment the job finishes
    sid, tid, ex = new_execution()
    job = ex["job_id"]
    poller.poll_once()
    wait_bridge(good, job, "running")
    (broot / "jobs" / job).mkdir(parents=True, exist_ok=True)
    big = "".join(f"line {i:05d} " + "x" * 38 + "\n" for i in range(4000))           # 200,000 bytes
    (broot / "jobs" / job / "stdout.log").write_text(big)
    (broot / "marks" / f"{job}.done").touch()
    wait_bridge(good, job, "completed")
    for _ in range(5):
        poller.poll_once()
        time.sleep(0.2)
    ex_row = row("executions", ex["id"])
    size = (broot / "jobs" / job / "stdout.log").stat().st_size
    as_text = sum(len(e["payload"]["text"].encode()) for e in events(sid, "execution.output")
                  if e["payload"]["stream"] == "stdout" and not e["payload"].get("aggregate"))
    check("B1 a job that finished with 200 KB of output: the execution is completed", ex_row["state"] == "completed")
    check("B2 all output was read before the execution closed", ex_row["stdout_offset"] == size,
          f"file={size} bytes, read up to offset {ex_row['stdout_offset']}")
    check("B3 every byte arrived as text (none replaced by an aggregate marker)", as_text == size,
          f"{as_text} of {size} bytes")

    # C. a wrong bridge token
    bad = bridge_client.BridgeClient(url, "wrong-token", timeout=5, retries=2)
    sid, tid, ex = new_execution()
    streaming.Poller(bad, interval=0.2, diff_interval=None).poll_once()
    ex_row, task = row("executions", ex["id"]), row("tasks", tid)
    check("C1 a wrong token does not fail the work (retry and back off instead)",
          ex_row["state"] == "queued" and task["state"] == "running",
          f"execution={ex_row['state']} task={task['state']} error={ex_row['error']}")

    # D. a bridge that accepts connections but never answers
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    held: list = []
    threading.Thread(target=lambda: [held.append(srv.accept()) for _ in range(50)], daemon=True).start()
    for _ in range(3):
        new_execution()
    slow = bridge_client.BridgeClient(f"http://127.0.0.1:{srv.getsockname()[1]}", TOKEN, timeout=1.0, retries=3)
    started = time.time()
    executions.reconcile_startup_live(slow, eng.read, eng.tx)          # the path the service takes at startup
    elapsed = time.time() - started
    srv.close()
    check("D1 startup reconciliation does not stall once the bridge is clearly down", elapsed < 6.0,
          f"3 in-flight executions took {elapsed:.1f}s")

    print(f"\n{sum(results)} passed, {len(results) - sum(results)} failed", flush=True)
    return all(results)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serve-bridge", nargs=2, metavar=("ROOT", "PORT"), help=argparse.SUPPRESS)
    ap.add_argument("--python", default=sys.executable, help="interpreter that has fastapi, uvicorn, httpx, pytest")
    args = ap.parse_args()
    if args.serve_bridge:
        serve_bridge(Path(args.serve_bridge[0]), int(args.serve_bridge[1]))
        return 0

    port = free_port()
    with tempfile.TemporaryDirectory(prefix="bridge-contract-", ignore_cleanup_errors=True) as tmp, \
            tempfile.TemporaryDirectory(prefix="eng-contract-", ignore_cleanup_errors=True) as etmp:
        broot = Path(tmp)
        proc = subprocess.Popen([args.python, str(Path(__file__).resolve()), "--serve-bridge", str(broot), str(port)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            if not wait_health(port):
                proc.terminate()
                err = (proc.stderr.read() if proc.stderr else b"").decode(errors="replace")[-800:]
                print("the bridge did not start (are fastapi, uvicorn, httpx and pytest installed?)\n" + err)
                return 2
            return 0 if drive(broot, Path(etmp), port) else 1
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    sys.exit(main())
