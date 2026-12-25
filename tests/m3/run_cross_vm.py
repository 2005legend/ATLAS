#!/usr/bin/env python3
"""Everything together on one machine: Telegram tool -> mission service (VM 1) -> the REAL bridge app (VM 2) -> dashboard server.

Real code on both sides, over real HTTP with real tokens. Scripted: the models, the web, the assistant, and dsh-ctl (so no
job really runs and nothing on a VM is touched). It also stops the bridge in the middle, twice.

    python tests/m3/run_cross_vm.py        # needs fastapi uvicorn httpx pytest; exit 0 only if every check passes
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "tests" / "m2"), str(REPO / "assistant" / "eng_service")]
import run_contract as m2  # noqa: E402

results: list[bool] = []


def check(name: str, ok, detail: str = "") -> None:
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)


def until(fn, secs: float = 15.0):
    end = time.time() + secs
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.15)
    return None


def http(method, url, token=None, body=None, headers=None):
    r = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                               headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=15) as x:
            return x.status, json.loads(x.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def start_bridge(root: Path, port: int) -> subprocess.Popen:
    p = subprocess.Popen([sys.executable, str(REPO / "tests/m2/run_contract.py"), "--serve-bridge", str(root), str(port)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not m2.wait_health(port):
        p.kill()
        raise SystemExit("the bridge did not start")
    return p


def stop(p: subprocess.Popen) -> None:
    p.terminate()
    p.wait(timeout=10)


def main() -> int:
    import uvicorn
    with tempfile.TemporaryDirectory(prefix="m3-", ignore_cleanup_errors=True) as tmp:
        t = Path(tmp)
        broot, eroot = t / "vm2", t / "vm1"
        eroot.mkdir(parents=True)
        for name, value in (("token", "full-token-for-this-test"), ("intake-token", "intake-token-for-this-test"), ("bridge-token", m2.TOKEN)):
            (eroot / name).write_text(value + "\n")
        bport, eport, dport = m2.free_port(), m2.free_port(), m2.free_port()
        os.environ.update(ENG_ROOT=str(eroot), ENG_BRIDGE_URL=f"http://127.0.0.1:{bport}", ENG_BRIDGE_TOKEN_FILE=str(eroot / "bridge-token"),
                          ENG_POLL_INTERVAL_S="0.3", MISSION_OWNER="Tester", MISSION_ENABLED="0")
        bridge = start_bridge(broot, bport)
        dash = None
        import app as eng
        from mission import crew, fakes
        try:
            srv = uvicorn.Server(uvicorn.Config(eng.app, host="127.0.0.1", port=eport, log_level="error"))
            threading.Thread(target=srv.run, daemon=True).start()
            if not until(lambda: srv.started):
                raise SystemExit("the mission service did not start")
            pa = fakes.FakePA()
            team = eng._crew = crew.Crew(eng, fakes.FakeLLM(), fakes.FakeWeb(), pa, interval=0.1)
            team.start()
            base, full = f"http://127.0.0.1:{eport}/mission", "full-token-for-this-test"

            def goal(i):
                return http("GET", f"{base}/goals/{i}", full)[1]

            def state(i, *want):
                return until(lambda: goal(i)["goal"]["state"] in want) and goal(i)["goal"]["state"]

            # ---- Telegram: Hermes calls these MCP tools
            sys.modules.setdefault("mcp", types.ModuleType("mcp"))
            sys.modules.setdefault("mcp.server", types.ModuleType("mcp.server"))
            fast = types.ModuleType("mcp.server.fastmcp")
            fast.FastMCP = lambda name: types.SimpleNamespace(tool=lambda: (lambda f: f), run=lambda: None)
            sys.modules["mcp.server.fastmcp"] = fast
            os.environ.update(MISSION_URL=base, MISSION_TOKEN_FILE=str(eroot / "intake-token"))
            spec = importlib.util.spec_from_file_location("mission_mcp", REPO / "assistant/mission_mcp/mission_mcp.py")
            tg = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(tg)

            r = tg.team_start("Do small models reason? Compare both sides")
            check("T1 a Telegram message becomes a goal", r.get("goal_id") and not r["already_existed"] and "No message is sent" in r["note"], str(r))
            check("T2 the same message again does not start a second one", tg.team_start("do small models reason? compare both sides")["already_existed"])
            state(r["goal_id"], "done")
            s = tg.team_status(r["goal_id"])
            check("T3 the cited result comes back to Telegram", s["state"] == "done" and "https://b.example/two" in s.get("result", ""))
            check("T4 unknown goal and bad action are reported, not hidden", tg.team_status(999)["error"] == "http_404" and "error" in tg.team_control(1, "approve"))

            # ---- a build across both VMs
            b = tg.team_start("Add a version endpoint", kind="build")["goal_id"]
            state(b, "awaiting_approval")
            check("X1 no job reaches VM 2 before the plan is approved", not list((broot / "workspaces").iterdir()) and "needs_owner" in tg.team_status(b))
            ask = [a for a in goal(b)["approvals"] if a["state"] == "pending"][0]
            code = http("POST", f"{base}/approvals/{ask['id']}", "intake-token-for-this-test", {"approved": True})[0]
            check("X2 the Telegram token cannot approve", code == 401 and goal(b)["goal"]["state"] == "awaiting_approval", f"HTTP {code}")

            stop(bridge)                                                      # VM 2 goes to sleep before the job is sent
            http("POST", f"{base}/approvals/{ask['id']}", full, {"approved": True})
            time.sleep(2)
            check("X3 with VM 2 down the job waits and the goal is still alive", goal(b)["goal"]["state"] == "running")
            bridge = start_bridge(broot, bport)

            def job():
                with eng.read() as c:
                    e = c.execute("SELECT * FROM executions WHERE session_id=? ORDER BY id DESC", (b,)).fetchone()
                return dict(e) if e and e["state"] == "running" else None
            ex = until(job, 40)
            check("X4 VM 2 is back: the job was sent, once", ex and len(list((broot / "workspaces").iterdir())) == 1, ex and ex["job_id"])
            jid = ex["job_id"]
            (broot / "jobs" / jid).mkdir(parents=True, exist_ok=True)
            (broot / "jobs" / jid / "stdout.log").write_text("editing app.py\nAuthorization: Bearer abcdefghijklmnop1234\nall tests pass\n")
            (broot / "snapshots" / jid).mkdir(parents=True, exist_ok=True)
            (broot / "snapshots" / jid / "changes.diff").write_text("--- a/app.py\n+++ b/app.py\n@@ -1 +1,3 @@\n+@app.get('/version')\n+def version(): return '1'\n")
            until(lambda: any(e["type"] == "execution.output" for e in http("GET", f"http://127.0.0.1:{eport}/sessions/{b}/events?limit=2000", full)[1]["events"]))
            (broot / "marks" / f"{jid}.done").touch()
            state(b, "awaiting_approval")
            ev = json.dumps(http("GET", f"http://127.0.0.1:{eport}/sessions/{b}/events?limit=2000", full)[1])
            check("X5 job output is streamed to VM 1 with secrets removed", "all tests pass" in ev and "abcdefghijklmnop1234" not in ev)
            ask = [a for a in goal(b)["approvals"] if a["state"] == "pending"][0]
            doc = http("GET", f"{base}/artifacts/{ask['payload']['artifact']}", full)[1]["content"]
            check("X6 the reviewer read the real patch from VM 2", "def version()" in doc and any(r_ == "review_build" and "def version()" in u for r_, u in team.llm.calls))

            # ---- the dashboard server, as the browser uses it
            (t / "none").write_text("x")
            dash = subprocess.Popen([sys.executable, str(REPO / "laptop/dashboard/server.py"), "--no-browser"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={
                **os.environ, "DASHBOARD_PORT": str(dport), "ENG_URL": f"http://127.0.0.1:{eport}", "ENG_TOKEN_FILE": str(eroot / "token"), "PA_TOKEN_FILE": str(t / "none"), "PA_URL": "http://127.0.0.1:9"})
            web = f"http://127.0.0.1:{dport}"

            def up():
                try:
                    return http("GET", web + "/eng/overview")[0] == 200
                except OSError:
                    return False
            until(up)
            seen = http("GET", web + "/eng/overview")[1]
            check("D1 the dashboard shows live state without holding a token", seen["approvals"] == 1 and len(seen["team"]) == 8)
            check("D2 other sites, other hosts and other paths are refused", [http("POST", f"{web}/eng/approvals/{ask['id']}", body={"approved": True}, headers=x)[0] for x in (
                {"Origin": "http://evil.example"}, {"Host": "evil.example"})] + [http("GET", web + "/eng/../sessions")[0]] == [403, 403, 403])
            http("POST", f"{web}/eng/approvals/{ask['id']}", body={"approved": True}, headers={"Origin": web})
            check("D3 approving in the dashboard finishes the build, nothing is merged", state(b, "done") == "done" and "nothing was merged" in goal(b)["goal"]["summary"])

            # ---- cancel reaches VM 2
            c2 = tg.team_start("Rename a variable in the dashboard", kind="build")["goal_id"]
            state(c2, "awaiting_approval")
            http("POST", f"{base}/approvals/{[a for a in goal(c2)['approvals'] if a['state'] == 'pending'][0]['id']}", full, {"approved": True})
            jid2 = until(lambda: (lambda e: e and e["state"] == "running" and e["job_id"])(
                next(iter(http("GET", f"{base}/tasks/{next((x['id'] for x in goal(c2)['tasks'] if x['kind'] == 'build'), 0)}", full)[1].get("executions", [])), None)), 20)
            tg.team_control(c2, "cancel")
            gone = until(lambda: http("GET", f"http://127.0.0.1:{bport}/jobs/{jid2}", m2.TOKEN)[1].get("state") == "cancelled", 20)
            check("X7 cancelling from Telegram stops the job on VM 2", jid2 and gone, str(jid2))

            # ---- reminders keep their own path
            check("R1 the team wrote nothing to tasks or reminders", pa.writes == [])
            team.stop()
            srv.should_exit = True
        finally:
            for p in (bridge, dash):
                if p and p.poll() is None:
                    stop(p)
    print(f"\n{sum(results)} passed, {len(results) - sum(results)} failed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
