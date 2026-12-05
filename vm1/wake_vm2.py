#!/usr/bin/env python3
"""Wake VM 2 (freellmapi + DSH) on demand — standalone, no agent message needed.

Same logic as the wake-vm2 agent:start hook, but runnable as a one-shot command
on VM 1 (or from cron/automation). Safe to run repeatedly: if freellmapi
already answers, it exits immediately.

On VM 1:
    python3 /data/hermes/mcp/wake_vm2.py            # or wherever you copy it
Ping env override: ATLAS_FREELLMAPI_PING (default http://VM2_TAILSCALE_IP:3001/api/ping)
Worker config: /data/pa/worker.json (unchanged — holds the InstaBox auth).
Exit code 0 = freellm reachable; 1 = failure.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

FREELLMAPI_PING = os.environ.get(
    "ATLAS_FREELLMAPI_PING", "http://VM2_TAILSCALE_IP:3001/api/ping"
)
WORKER_CONF = "/data/pa/worker.json"


def _ok(url: str, timeout: float) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def main() -> int:
    if _ok(FREELLMAPI_PING, 2):
        print("freellmapi already awake")
        return 0
    try:
        conf = json.load(open(WORKER_CONF))
        req = urllib.request.Request(
            conf["url"].rstrip("/") + "/wake/vm2",
            method="POST",
            data=b"{}",
            headers={
                "Authorization": f"Bearer {conf['secret']}",
                "Content-Type": "application/json",
                "User-Agent": "atlas-wake-cli/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            res = r.read(300).decode(errors="replace")
    except Exception as e:
        print(f"wake request failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    deadline = time.time() + 60
    while time.time() < deadline:
        if _ok(FREELLMAPI_PING, 3):
            print(f"VM 2 woken ({res.strip()[:120]})")
            return 0
        print("waiting for freellmapi...", file=sys.stderr)
        time.sleep(3)
    print(f"freellmapi still down after 60 s ({res.strip()[:120]})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
