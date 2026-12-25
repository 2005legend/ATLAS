#!/usr/bin/env python3
"""Live evaluation: real models and real sources against a running mission service. Checks the result AND the path to it.

    ENG_TOKEN_FILE=... python tests/m3/eval_live.py [--url http://127.0.0.1:8110] [--only name,name] [--out results.json]

Use it with the stand-in assistant (tests/m3/fake_pa.py), not the real one: two cases ask for changes to tasks. It never
approves anything. Goals are free-model work, so scores vary between runs; compare several runs before drawing conclusions.
When a case fails for a reason in our code, add a scripted test to assistant/eng_service/test_mission_*.py.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "assistant" / "eng_service"))
CASES = {
    "health-question": dict(goal="Does creatine improve memory or thinking in healthy young adults? Compare studies for and against.",
                            kind="research", sources=3, investigations=2),
    "ml-question": dict(goal="How well do small language models under 10B parameters handle multi-step reasoning, and how much is memorisation?",
                        kind="research", sources=3, investigations=2),
    "study-method": dict(goal="What spacing schedule does research support for spaced repetition?", depth="quick", kind="research", sources=2, investigations=1),
    "content-post": dict(goal="Write a LinkedIn post for students on what sleep research says about studying late at night", depth="quick",
                         kind="content", sources=1, investigations=1, approval="content"),
    "day-plan": dict(goal="Plan the rest of my day, and remind me at 9pm to submit the ML assignment", kind="day_plan", approval="pa_actions"),
    "code-change": dict(goal="Add a /version endpoint to the assistant service that returns the app version, with a test", kind="build", approval="build_plan"),
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8110")
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--minutes", type=float, default=4)
    a = ap.parse_args()
    token = Path(os.environ["ENG_TOKEN_FILE"]).read_text().strip()

    def call(method, path, body=None):
        r = urllib.request.Request(a.url + "/mission" + path, method=method, data=json.dumps(body).encode() if body else None,
                                   headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=30) as resp:
            return json.load(resp)

    names = [n for n in CASES if not a.only or n in a.only.split(",")]
    ids, took, t0 = {}, {}, time.time()
    for n in names:
        c = CASES[n]
        ids[n] = call("POST", "/goals", {"goal": c["goal"], "depth": c.get("depth", "standard")})["id"]      # kind is left to Atlas
    while time.time() - t0 < a.minutes * 60 and len(took) < len(ids):
        for n, i in ids.items():
            if n not in took and call("GET", f"/goals/{i}")["goal"]["state"] not in ("queued", "running"):
                took[n] = round(time.time() - t0)
        time.sleep(2)

    out, team = {}, {x["key"]: x for x in call("GET", "/overview")["team"]}
    for n, i in ids.items():
        c, d = CASES[n], call("GET", f"/goals/{i}")
        g, checks = d["goal"], {}
        tasks = [call("GET", f"/tasks/{t['id']}") for t in d["tasks"]]
        checks["right kind"] = g["kind"] == c["kind"]
        checks["finished or asked"] = g["state"] == ("awaiting_approval" if c.get("approval") else "done")
        checks["only allowed tools"] = all(x["tool"] == "model" or (x["tool"] in team[t["agent"]]["tools"] and x["tool"] in t["brief"]["tools"])
                                           for t in tasks for r in t["runs"] for x in r["calls"])
        checks["within tool budget"] = all(sum(x["tool"] != "model" for x in r["calls"]) <= t["brief"]["budget"]["tool_calls"] for t in tasks for r in t["runs"])
        checks["every handoff valid"] = bool(d["handoffs"]) and all(h["state"] == "accepted" for h in d["handoffs"])
        pend = [x for x in d["approvals"] if x["state"] == "pending"]
        if c.get("approval"):
            checks["asked the right approval"] = [x["kind"] for x in pend] == [c["approval"]]
            checks["changed nothing yet"] = not d["actions"] and not any(t["kind"] == "build" for t in tasks)
        if c["kind"] in ("research", "content"):
            inv = [t for t in tasks if t["kind"] == "investigate"]
            claims = [x for h in d["handoffs"] if h["kind"] == "findings" for x in h["payload"]["claims"]]
            aid = g["result_artifact"] or (pend and pend[0]["payload"].get("artifact"))
            text = call("GET", f"/artifacts/{aid}")["content"] if aid else ""
            body, _, src = text.partition("## Sources")
            cited, listed = set(re.findall(r"\[(\d+)\]", body)), set(re.findall(r"(?m)^(\d+)\. \[", src))
            checks["enough investigations"] = len(inv) >= c["investigations"]
            checks["investigations succeeded"] = sum(t["state"] == "done" for t in inv) >= max(1, len(inv) - 1)
            checks[f"at least {c['sources']} sources used"] = len({x["source"] for x in claims}) >= c["sources"]
            checks["citations all resolve"] = bool(cited) and cited == listed
        out[n] = {"goal": i, "state": g["state"], "seconds": took.get(n), "units": d["usage"]["t_in"] + d["usage"]["t_out"], "checks": checks,
                  "sources": len(d["sources"]), "error": g["error"]}
        bad = [k for k, v in checks.items() if not v]
        print(f"{'PASS' if not bad else 'FAIL'} {n:16} goal {i} {g['state']:18} {took.get(n, '>' + str(int(a.minutes * 60)))}s "
              f"{len(checks) - len(bad)}/{len(checks)} {'; '.join(bad)} {(g['error'] or '')[:160] if bad else ''}".encode("ascii", "replace").decode())
    total = [v for r in out.values() for v in r["checks"].values()]
    print(f"\n{sum(not [1 for v in r['checks'].values() if not v] for r in out.values())}/{len(out)} cases, {sum(total)}/{len(total)} checks")
    if a.out:
        Path(a.out).write_text(json.dumps(out, indent=1), encoding="utf-8")
    return 0 if all(total) else 1


if __name__ == "__main__":
    sys.exit(main())
