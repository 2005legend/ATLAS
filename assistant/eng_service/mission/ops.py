"""Operations (Pulse): schedules, health checks, stuck work, approved actions and result messages."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta

import httpx

import bridge_client

from . import config, llm, pa, store

GRACE_S = 3 * 3600        # a run missed by more than this (the VM was asleep) is skipped, not run late
DEFAULTS = (
    ("health", "Pulse: health check", "pulse", "every 30m", {"do": "health"}, 1),
    ("day-plan", "Compass: morning plan", "compass", "daily 07:30",
     {"do": "goal", "kind": "day_plan", "goal": "Plan my day from my tasks and habits"}, 0),
    ("ai-scan", "Scout: AI research scan", "scout", "daily 07:00",
     {"do": "goal", "kind": "research", "depth": "quick", "goal": "What notable new results about small language models appeared recently?"}, 0),
)
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def next_run(spec: str, after: float) -> float:
    """Specs: 'every 30m', 'every 6h', 'daily 07:30', 'weekly sun 18:00' (owner's time zone)."""
    if m := re.fullmatch(r"every (\d{1,4})(m|h)", spec):
        step = int(m[1]) * (60 if m[2] == "m" else 3600)
        if step < 300:
            raise ValueError("the shortest interval is 5 minutes")
        return after + step
    m = re.fullmatch(r"(?:daily|weekly (mon|tue|wed|thu|fri|sat|sun)) ([01]\d|2[0-3]):([0-5]\d)", spec)
    if not m:
        raise ValueError("use 'every 30m', 'daily 07:30' or 'weekly sun 18:00'")
    base = datetime.fromtimestamp(after, config.tz())
    t = base.replace(hour=int(m[2]), minute=int(m[3]), second=0, microsecond=0)
    while t.timestamp() <= after or (m[1] and DAYS[t.weekday()] != m[1]):
        t += timedelta(days=1)
    return t.timestamp()


def seed(c) -> None:
    for id_, name, agent, spec, payload, on in DEFAULTS:
        c.execute("INSERT OR IGNORE INTO mc_schedules (id, name, agent, spec, payload, enabled, next_run) VALUES (?,?,?,?,?,?,?)",
                  (id_, name, agent, spec, json.dumps(payload), on,
                   time.time() if id_ == "health" else next_run(spec, time.time())))        # check health right away on a new install


class Ops:
    def __init__(self, crew):
        self.crew, self.eng = crew, crew.eng
        self._health_at = 0.0

    def tick(self) -> None:
        for r in self._due():
            self.run_schedule(r)
        self.apply_actions()
        self.send_messages()

    # -- schedules
    def _due(self) -> list[dict]:
        now, out = time.time(), []
        with self.eng.tx() as c:
            for r in c.execute("SELECT * FROM mc_schedules WHERE enabled=1 AND next_run<=?", (now,)).fetchall():
                late = now - r["next_run"]
                c.execute("UPDATE mc_schedules SET next_run=? WHERE id=?", (next_run(r["spec"], now), r["id"]))
                if late > GRACE_S and not r["spec"].startswith("every"):
                    c.execute("UPDATE mc_schedules SET last_state=? WHERE id=?", (f"missed ({late / 3600:.0f} h late)", r["id"]))
                    continue
                out.append(dict(r))
        return out

    def run_schedule(self, r: dict) -> str:
        p, state = json.loads(r["payload"]), "ok"
        if p["do"] == "health":
            bad = self.check_health()
            state = "ok" if not bad else "problems: " + ", ".join(bad)
        else:
            day = datetime.now(config.tz()).strftime("%Y-%m-%d %H")
            with self.eng.tx() as c:
                g, dup = store.create_goal(c, p["goal"], kind=p["kind"], source="schedule", source_ref=f"{r['id']}:{day}",
                                           depth=p.get("depth", "standard"))
                state = f"{'already running' if dup else 'started'} goal {g['session_id']}"
        with self.eng.tx() as c:
            c.execute("UPDATE mc_schedules SET last_run=?, last_state=? WHERE id=?", (time.time(), state, r["id"]))
        return state

    # -- health
    def check_health(self) -> list[str]:
        def get(url: str, headers=None):
            r = httpx.get(url, timeout=6, headers=headers)
            r.raise_for_status()
            return r

        def gateway(ep) -> str:
            if not ep.key:
                raise RuntimeError("the key file is missing or empty (MISSION_LLM_KEY_FILE)")
            return f"{len(get(ep.base_url + '/models', {'Authorization': 'Bearer ' + ep.key}).json()['data'])} models"

        checks = {}
        eps = self.crew.llm.endpoints
        for ep in eps[:1]:
            checks["Model gateway (VM 2)"] = lambda: gateway(ep)
        if self.crew.pa:
            checks["Assistant service (VM 1)"] = lambda: f"{self.crew.pa.http.get('/health').raise_for_status().json().get('open_tasks', '?')} open tasks"
        bridge = self.crew.bridge()
        if bridge:
            checks["DSH bridge (VM 2)"] = lambda: _bridge(bridge)
        found = {}
        for name, fn in checks.items():
            t = time.monotonic()
            try:
                ok, detail = True, fn()
            except bridge_client.BridgeAuthError:
                ok, detail = False, "the bridge refused our token"
            except RuntimeError as e:
                ok, detail = False, str(e)
            except Exception as e:
                ok, detail = False, type(e).__name__ + (f" {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else "")
            found[name] = (ok, detail, int((time.monotonic() - t) * 1000))
        for name, there in (("Model gateway (VM 2)", eps), ("Assistant service (VM 1)", self.crew.pa), ("DSH bridge (VM 2)", bridge)):
            if not there:
                found[name] = (False, "not configured", 0)
        with self.eng.tx() as c:
            stuck = find_stuck(c)
            found["Work queue"] = (not stuck, f"{len(stuck)} stuck" if stuck else "nothing stuck", 0)
            ts = self.eng.now_iso()
            for name, (ok, detail, ms) in found.items():
                c.execute("INSERT INTO mc_health (component, ok, detail, ms, changed_at, checked_at) VALUES (?,?,?,?,?,?) ON CONFLICT"
                          "(component) DO UPDATE SET changed_at=CASE WHEN ok!=excluded.ok THEN excluded.changed_at ELSE changed_at END,"
                          " ok=excluded.ok, detail=excluded.detail, ms=excluded.ms, checked_at=excluded.checked_at",
                          (name, int(ok), store.clean(detail)[:200], ms, ts, ts))
            suggest(c)
        return [n for n, (ok, d, _) in found.items() if not ok and d != "not configured"]

    # -- approved actions on the assistant: each is applied once, or marked unknown
    def apply_actions(self) -> None:
        with self.eng.read() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM mc_actions WHERE state='approved' ORDER BY id LIMIT 10")]
        for r in rows:
            if self.crew.pa is None:
                return
            p = json.loads(r["payload"])
            path, body = (("/tasks", {"title": p["title"], "due": p.get("when") or None}) if r["kind"] == "task_add"
                          else ("/reminders", {"text": p["title"], "when": p.get("when") or "in 1 hour"}))
            self._mark("mc_actions", r["id"], "applying")
            try:
                out = self.crew.pa.write(path, body)
                state, result = "applied", str(out.get("due_local") or out.get("due") or out.get("id") or "saved")
            except llm.Outage as e:
                self._mark("mc_actions", r["id"], "approved", str(e))       # it never arrived: safe to try again
                return
            except pa.Rejected as e:
                state, result = "failed", str(e)
            except pa.Ambiguous as e:
                state, result = "unknown", f"{e}; check your task list before adding it again"
            self._mark("mc_actions", r["id"], state, result)
            with self.eng.tx() as c:
                store.event(c, r["session_id"], f"action.{state}", "compass", title=p["title"], result=result)

    def _mark(self, table: str, id_: int, state: str, result: str = "") -> None:
        with self.eng.tx() as c:
            c.execute(f"UPDATE {table} SET state=?, result=?, updated_at=? WHERE id=?",
                      (state, store.clean(result)[:400], self.eng.now_iso(), id_))

    # -- result messages: delivered by the existing reminder path, so Telegram has one sender
    def send_messages(self) -> None:
        if config.env("MISSION_NOTIFY", "off") != "telegram" or self.crew.pa is None:
            return
        with self.eng.tx() as c:
            r = c.execute("SELECT * FROM mc_outbox WHERE state='pending' AND next_at<=? ORDER BY id LIMIT 1", (time.time(),)).fetchone()
            if r is None:
                return
            c.execute("UPDATE mc_outbox SET state='sending', attempts=attempts+1 WHERE id=?", (r["id"],))
        state, err, wait = "sent", None, 0
        try:
            self.crew.pa.write("/reminders", {"text": r["text"], "when": "in 1 minute"})
        except llm.Outage as e:
            state, err, wait = "pending" if r["attempts"] < 20 else "failed", str(e), min(900, 30 * 2 ** min(r["attempts"], 5))
        except pa.Rejected as e:
            state, err = "failed", str(e)
        except pa.Ambiguous as e:
            state, err = "unknown", str(e)
        with self.eng.tx() as c:
            c.execute("UPDATE mc_outbox SET state=?, error=?, next_at=?, sent_at=? WHERE id=?",
                      (state, err, time.time() + wait, self.eng.now_iso() if state == "sent" else None, r["id"]))


def _bridge(bridge) -> str:
    try:
        bridge.quick_status("eng-000000000000")
    except bridge_client.BridgeNotFound:
        return "reachable, token accepted"
    return "reachable"


def find_stuck(c) -> list[dict]:
    """Work that needs a look: silent runs, long waits, tasks on their last attempt."""
    out, now = [], time.time()
    for r in c.execute("SELECT t.id, t.session_id, t.state, t.attempts, t.max_attempts, t.updated_at, t.heartbeat_at, m.title, m.agent, m.kind,"
                       " m.note, m.outage_since FROM tasks t JOIN mc_tasks m ON m.task_id=t.id JOIN mc_goals g ON g.session_id=t.session_id"
                       " WHERE t.state IN ('ready','running') AND t.review_state!='pending' AND g.paused=0"):
        age = now - datetime.fromisoformat(r["heartbeat_at"] or r["updated_at"]).timestamp()
        why = None
        if r["state"] == "running" and r["kind"] != "build" and age > 180:
            why = f"no sign of life for {age / 60:.0f} min"
        elif r["outage_since"] and now - r["outage_since"] > 600:
            why = f"waiting for {(now - r['outage_since']) / 60:.0f} min: {r['note']}"
        elif r["note"].startswith("waiting: the VM 2 bridge"):
            why = r["note"]
        elif r["state"] == "ready" and r["attempts"] and r["attempts"] >= r["max_attempts"] - 1:
            why = f"on its last attempt: {r['note']}"
        if why:
            out.append({"task_id": r["id"], "goal_id": r["session_id"], "title": r["title"], "agent": r["agent"], "why": why})
    return out


def suggest(c) -> None:
    """Turn a repeated failure into a proposal for a person to review. Nothing is changed here."""
    since = datetime.fromtimestamp(time.time() - 7 * 86400).astimezone().isoformat(timespec="seconds")
    for r in c.execute("SELECT agent, substr(error,1,60) e, COUNT(*) n, MAX(session_id) sid FROM mc_runs WHERE state='failed' AND started_at>=?"
                       " GROUP BY agent, e HAVING n>=4", (since,)).fetchall():
        store.propose(c, "pulse", r["sid"], f"{r['agent'].capitalize()} keeps failing: {r['e']}",
                      f"This error stopped {r['n']} runs in the last 7 days.",
                      f"Find the cause of '{r['e']}' in the {r['agent']} agent (assistant/eng_service/mission) and add a regression test.")
