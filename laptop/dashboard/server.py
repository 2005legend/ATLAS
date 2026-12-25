"""Local dashboard for the personal assistant and the agent team (Mission Control, at /mission). Run on the laptop:  python dashboard/server.py
Then open http://127.0.0.1:8765

Serves index.html and proxies a fixed allow-list of API calls to the assistant service on VM 1 over Tailscale.
The bearer token stays in this process (read from %USERPROFILE%/.hermes-dashboard/token), never in the browser.
Listens on 127.0.0.1 only, so nothing else on your network can use it. With DASHBOARD_PHONE=1 (mission.ps1 -Phone) `tailscale serve`
may forward requests from your own phones; other devices, your VMs included, are refused: they must not be able to press Approve.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PA_URL = os.environ.get("PA_URL", "http://VM1_TAILSCALE_IP:8100")
TOKEN_FILE = Path(os.environ.get("PA_TOKEN_FILE", Path.home() / ".hermes-dashboard" / "token"))
PORT = int(os.environ.get("DASHBOARD_PORT", "8765"))
# Mission Control talks to atlas-eng on VM 1, which listens on loopback only: open the tunnel first (mission.ps1 does it)
ENG_URL = os.environ.get("ENG_URL", "http://127.0.0.1:8110")
ENG_TOKEN_FILE = Path(os.environ.get("ENG_TOKEN_FILE", Path.home() / ".hermes-dashboard" / "eng-token"))
LOCAL = (f"127.0.0.1:{PORT}", f"localhost:{PORT}")
PHONE = os.environ.get("DASHBOARD_PHONE") == "1"
TAILSCALE = os.environ.get("TAILSCALE_EXE", "tailscale")
_seen, _lock = {"at": 0.0, "hosts": set(), "phones": set()}, threading.Lock()


def network() -> tuple[set, set]:
    """(names this laptop has on the private network, addresses of the owner's phones), from Tailscale; kept 20 s. Empty on any problem."""
    with _lock:
        if not _seen["at"] or time.monotonic() - _seen["at"] > 20:
            try:
                d = json.loads(subprocess.run([TAILSCALE, "status", "--json"], capture_output=True, timeout=10, check=True,
                                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout)
                me = d["Self"]
                full = me["DNSName"].rstrip(".").lower()
                hosts = {f"{h}:{PORT}" for h in (full, full.split(".")[0], *me["TailscaleIPs"]) if h}
                phones = {ip for p in (d.get("Peer") or {}).values() if p.get("UserID") == me["UserID"] and not p.get("Tags")
                          and p.get("OS") in ("android", "iOS") for ip in p.get("TailscaleIPs") or []}
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, AttributeError):
                hosts, phones = set(), set()
            _seen.update(at=time.monotonic(), hosts=hosts, phones=phones)
        return _seen["hosts"], _seen["phones"]


STATIC = {"/mission": ("index.html", "text/html"), "/mission/style.css": ("style.css", "text/css"),
          "/mission/app.js": ("app.js", "text/javascript"), "/mission/office.js": ("office.js", "text/javascript")}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

# (method, path regex) the browser may call; everything else is refused
ALLOWED = [
    ("GET", r"/system"), ("GET", r"/agenda(\?days=\d+)?"), ("GET", r"/tasks(\?[\w=&%+.-]*)?"),
    ("GET", r"/inbox(\?[\w=&%+.-]*)?"), ("GET", r"/reminders(\?[\w=&%+.-]*)?"), ("GET", r"/habits(\?[\w=&%+.-]*)?"),
    ("GET", r"/expenses/summary(\?[\w=&%+.-]*)?"), ("GET", r"/expenses(\?[\w=&%+.-]*)?"),
    ("POST", r"/tasks"), ("POST", r"/tasks/\d+/done"), ("PATCH", r"/tasks/\d+"), ("DELETE", r"/tasks/\d+"),
    ("POST", r"/inbox"), ("POST", r"/reminders"), ("POST", r"/reminders/r[0-9a-f]{8}/(cancel|snooze)"),
    ("POST", r"/habits/\d+/checkin"), ("POST", r"/expenses"), ("POST", r"/parse_time"),
    # v2 modules: read views plus one-click actions (close follow-up, stop focus, mark a revision)
    ("GET", r"/projects(\?[\w=&%+.-]*)?"), ("GET", r"/followups(\?[\w=&%+.-]*)?"), ("GET", r"/applications(\?[\w=&%+.-]*)?"),
    ("GET", r"/focus/stats(\?[\w=&%+.-]*)?"), ("GET", r"/learning"), ("GET", r"/revise/due(\?days=\d+)?"),
    ("POST", r"/followups/\d+/done"), ("POST", r"/focus/stop"), ("POST", r"/revise/\d+"),
]
ENG_ALLOWED = [
    ("GET", r"/(overview|goals|tasks|approvals|content|memory|schedules|ops|artifacts)"), ("GET", r"/feed\?after=\d+(&goal=\d+)?"),
    ("GET", r"/(goals|tasks|artifacts)/\d+"), ("POST", r"/(goals|content|memory)"), ("POST", r"/goals/\d+/(pause|resume|cancel)"),
    ("PATCH", r"/tasks/\d+"), ("POST", r"/tasks/\d+/retry"), ("POST", r"/(approvals|proposals)/\d+"), ("POST", r"/artifacts/\d+/review"),
    ("POST", r"/content/\d+/(start|reject)"), ("DELETE", r"/memory/\d+"), ("PATCH", r"/schedules/[a-z-]{1,40}"),
    ("POST", r"/schedules/[a-z-]{1,40}/run"), ("POST", r"/agents/[a-z]{1,20}/(pause|resume)"),
]


class Handler(BaseHTTPRequestHandler):
    server_version = "pa-dashboard/1.0"

    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json", csp: str = ""):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if csp:
            self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        self.wfile.write(body)

    def _refused(self) -> str:
        """Why this request may not be served, or "". Anything that came through tailscale serve carries X-Forwarded-For."""
        host, origin = (self.headers.get("Host") or "").lower(), self.headers.get("Origin")
        via = self.headers.get_all("X-Forwarded-For") or []
        if via or any(h.lower().startswith("tailscale-") for h in self.headers):
            hosts, phones = network() if PHONE else (set(), set())
            if len(via) != 1 or via[0].strip() not in phones:
                return "this device is not one of your phones"
            if host not in hosts:
                return "bad host"
        elif host not in LOCAL:                              # blocks DNS rebinding
            return "bad host"
        # simple CSRF guard: only our own page (same origin) may call the API
        if origin and origin.lower() not in ({f"http://{h}" for h in LOCAL} if not via else {f"http://{host}"}):
            return "bad origin"
        return ""

    def _proxy(self, method: str):
        eng = self.path.startswith("/eng/")
        path = self.path[len("/eng" if eng else "/api"):]
        if not any(m == method and re.fullmatch(p, path) for m, p in (ENG_ALLOWED if eng else ALLOWED)):
            return self._send(403, b'{"detail":"not allowed from the dashboard"}')
        why = self._refused()
        if why:
            return self._send(403, json.dumps({"detail": why}).encode())
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(min(length, 64_000)) if length else None
        try:
            token = (ENG_TOKEN_FILE if eng else TOKEN_FILE).read_text().strip()
        except OSError:
            return self._send(503, json.dumps({"detail": "Token file missing on this laptop: "
                                               + (ENG_TOKEN_FILE if eng else TOKEN_FILE).name}).encode())
        req = urllib.request.Request((ENG_URL + "/mission" if eng else PA_URL) + path, data=body, method=method, headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return self._send(r.status, r.read())
        except urllib.error.HTTPError as e:
            return self._send(e.code, e.read())
        except OSError as e:
            if eng:
                return self._send(503, json.dumps({"detail": f"The agent team's service is unreachable ({type(e).__name__}). "
                                                   "Is VM 1 awake and the tunnel open? Run .\\mission.ps1"}).encode())
            return self._send(503, json.dumps({"detail": f"VM 1 unreachable ({type(e).__name__}). "
                                               "Is Tailscale on, and is VM 1 awake? Run .\\wake-vms.ps1"}).encode())

    def do_GET(self):
        why = self._refused()
        if why:
            return self._send(403, json.dumps({"detail": why}).encode())
        if self.path in ("/", "/index.html"):
            return self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if self.path.rstrip("/") in STATIC:
            name, ctype = STATIC[self.path.rstrip("/")]
            return self._send(200, (HERE / "mission" / name).read_bytes(), ctype + "; charset=utf-8", CSP)
        if self.path.startswith(("/api/", "/eng/")):
            return self._proxy("GET")
        self._send(404, b'{"detail":"not found"}')

    def do_POST(self):
        self._proxy("POST") if self.path.startswith(("/api/", "/eng/")) else self._send(404, b"{}")

    def do_PATCH(self):
        self._proxy("PATCH") if self.path.startswith(("/api/", "/eng/")) else self._send(404, b"{}")

    def do_DELETE(self):
        self._proxy("DELETE") if self.path.startswith(("/api/", "/eng/")) else self._send(404, b"{}")


if __name__ == "__main__":
    if not TOKEN_FILE.exists() and not ENG_TOKEN_FILE.exists():
        sys.exit(f"Token file missing: {TOKEN_FILE}")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}" + ("/mission" if "--mission" in sys.argv else "")
    print(f"Dashboard on {url}  (Ctrl+C to stop)")
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
