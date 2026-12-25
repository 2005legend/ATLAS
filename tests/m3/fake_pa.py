"""A stand-in for the assistant service, for local runs: sample tasks, and it remembers what was added. Nothing is real.

    python tests/m3/fake_pa.py [port]        (default 8100, loopback only, any bearer token)
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TASKS = [{"id": 1, "title": "Finish ML assignment 3", "priority": "high", "category": "college", "status": "open", "due": "today 23:59"},
         {"id": 2, "title": "Reply to internship email", "priority": "urgent", "category": "internship", "status": "open", "due": "yesterday 18:00"},
         {"id": 3, "title": "Read two papers for the survey", "priority": "medium", "category": "research", "status": "open", "due": None}]
REMINDERS = []
PROJECTS = [{"id": 1, "name": "Sample survey paper", "status": "active", "description": "Sample data", "deadline": "31 Jan", "days_left": 37,
             "tasks_open": 4, "tasks_done": 3, "progress_pct": 43, "next_milestone": {"title": "Outline", "due": "2 Jan"}}]


def get(path):
    return {"/health": {"ok": True, "open_tasks": len(TASKS)},
            "/agenda": {"now": "sample", "overdue": TASKS[1:2], "today": TASKS[:1], "no_deadline_top": TASKS[2:], "inbox_new": 2, "done_today": 1},
            "/habits": {"count": 1, "habits": [{"name": "Gym", "schedule": "daily", "streak": 4}]}, "/followups": {"count": 0, "followups": []}, "/calendar": {"connected": False, "count": 0, "events": []},
            "/tasks": {"count": len(TASKS), "tasks": TASKS}, "/reminders": {"count": len(REMINDERS), "reminders": REMINDERS},
            "/projects": {"count": 1, "projects": PROJECTS}, "/inbox": {"count": 0, "items": []}}.get(path.split("?")[0])


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _out(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        d = get(self.path)
        self._out(200 if d else 404, d or {"detail": "not in the stand-in"})

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path == "/tasks":
            TASKS.append({"id": len(TASKS) + 1, "title": b["title"], "priority": b.get("priority", "medium"), "status": "open", "due": b.get("due")})
            return self._out(201, TASKS[-1])
        if self.path == "/reminders":
            REMINDERS.append({"id": f"r{len(REMINDERS) + 1:08x}", "text": b["text"], "due": b.get("when"), "status": "pending", "repeat": "none"})
            return self._out(201, REMINDERS[-1])
        self._out(404, {"detail": "not in the stand-in"})


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8100
    print(f"stand-in assistant on http://127.0.0.1:{port} (sample data)")
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
