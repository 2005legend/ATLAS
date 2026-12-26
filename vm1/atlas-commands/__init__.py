"""Slash commands for the agent team and the personal assistant. A command goes straight to the service: no model is asked, so
"/research ..." always reaches the team. Uses the intake token, which cannot approve anything."""
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)
SERVICES = {
    "team": (os.environ.get("MISSION_URL", "http://127.0.0.1:8110/mission"), Path(os.environ.get("MISSION_TOKEN_FILE", "/data/eng/intake-token"))),
    "pa": (os.environ.get("PA_URL", "http://127.0.0.1:8100"), Path(os.environ.get("PA_TOKEN_FILE", "/data/pa/token"))),
}
STATES = {"queued": "waiting to start", "running": "working on it", "awaiting_approval": "needs your approval on the dashboard",
          "done": "finished", "failed": "did not finish", "cancelled": "cancelled"}
CATEGORIES = ("food", "transport", "shopping", "bills", "education", "health", "entertainment", "rent", "other")
SHOWN = 20


class Problem(Exception):
    """Something to tell the user, in plain words."""


def call(service: str, method: str, path: str, body: dict | None = None) -> dict:
    base, token = SERVICES[service]
    req = urllib.request.Request(base.rstrip("/") + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + token.read_text().strip(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("detail")
        except Exception:
            detail = None
        if isinstance(detail, list):                    # validation errors: say what is wrong, not where in the code
            detail = "; ".join(str(d.get("msg", "")) for d in detail)
        raise Problem(str(detail or f"error {e.code}")) from None


def number(arg: str, usage: str) -> int:
    m = re.fullmatch(r"(?:goal\s*)?#?(\d{1,9})", arg.strip(), re.I)
    if not m:
        raise Problem(usage)
    return int(m[1])


def more(n: int) -> str:
    return f"\n… and {n - SHOWN} more" if n > SHOWN else ""


# ---------- the agent team ----------
def start(kind: str, depth: str, example: str, prefix: str = ""):
    def run(arg: str, api) -> str:
        if not arg:
            raise Problem(f"Write what you want after the command, e.g.\n{example}")
        r = api("team", "POST", "/goals", {"goal": prefix + arg, "kind": kind, "depth": depth})
        out = f"🚀 Goal {r['id']} " + ("is already with the team" if r["duplicate"] else "started") + f": {r['title']}"
        if not r["crew_running"]:
            return out + "\n⚠️ It is saved, but the team is switched off, so nothing will happen yet."
        return out + ("\nYou get a message when it is ready." if r.get("messages_on") else "") + f"\nProgress: /goals {r['id']}"
    return run


def goal_line(g: dict) -> str:
    state = "paused" if g.get("paused") else STATES.get(g["state"], g["state"])
    return f"{g['id']}. {g['title'][:80]}: {state}"


def goals(arg: str, api) -> str:
    if not arg:
        found = api("team", "GET", "/goals?limit=8")["goals"]
        return "Latest goals:\n" + "\n".join(map(goal_line, found)) + "\n\nDetails: /goals 12 · Report: /result 12" if found else \
            "No goals yet. Start one with /team"
    gid = number(arg, "Give the goal number, e.g. /goals 12")
    r = api("team", "GET", f"/goals/{gid}")
    g, out = r["goal"], []
    out.append(goal_line(g))
    out.append(f"Steps: {g['tasks_done']} of {g['tasks_total']} done")
    out += [f"• {t['agent'].capitalize()} is working on: {t['title']}" for t in r["tasks"] if t["state"] == "running"]
    out += [f"✋ Needs you on the dashboard: {a['payload']['title']}" for a in r["approvals"] if a["state"] == "pending"]
    if g["state"] == "failed" and g.get("error"):
        out.append(f"Reason: {g['error']}")
    if r["result"]:
        out.append(f"Read it: /result {gid}")
    return "\n".join(out)


def result(arg: str, api) -> str:
    gid = number(arg, "Give the goal number, e.g. /result 12")
    r = api("team", "GET", f"/goals/{gid}")
    return r["result"] or f"There is no result yet.\n{goal_line(r['goal'])}"


def control(action: str, said: str):
    def run(arg: str, api) -> str:
        gid = number(arg, f"Give the goal number, e.g. /{action}goal 12")
        r = api("team", "POST", f"/goals/{gid}/{action}")
        if action == "cancel" and r["state"] != "cancelled":
            return f"Goal {gid} was not cancelled: it is already {STATES.get(r['state'], r['state'])}."
        return f"{said} goal {gid}."
    return run


# ---------- the personal assistant ----------
def task_line(t: dict) -> str:
    return f"{t['id']}. {t['title']}" + (f" ({'⚠️ was ' if t['overdue'] else ''}due {t['due']})" if t.get("due") else "") + \
        (" ❗" if t["priority"] in ("high", "urgent") else "")


def todo(arg: str, api) -> str:
    if not arg:
        r = api("pa", "GET", "/tasks?status=open")
        return f"Open tasks ({r['count']}):\n" + "\n".join(map(task_line, r["tasks"][:SHOWN])) + more(len(r["tasks"])) + \
            "\n\nFinish one: /done 7" if r["tasks"] else "No open tasks 🎉"
    title, due = arg, None
    m = re.match(r"(.+)\s+by\s+(.{2,60})$", arg, re.I | re.S)
    if m:                                               # "essay by Friday" has a deadline, "read book by Tolkien" does not
        try:
            api("pa", "POST", "/parse_time", {"text": m[2]})
            title, due = m[1].strip(), m[2]
        except Problem:
            pass
    t = api("pa", "POST", "/tasks", {"title": title, "due": due})
    return "✅ Added " + task_line(t)


def done(arg: str, api) -> str:
    tid = number(arg, "Give the task number, e.g. /done 7\nSee the numbers with /todo")
    t = api("pa", "POST", f"/tasks/{tid}/done", {})
    return f"✅ Done: {t.get('title', f'task {tid}')}"


def remind(arg: str, api) -> str:
    if not arg:
        r = api("pa", "GET", "/reminders?status=pending")["reminders"]
        lines = [f"• {x['due_local']}: {x['text'][:100]}" + (f" ({x['repeat']})" if x["repeat"] != "none" else "") for x in r[:SHOWN]]
        return "Coming reminders:\n" + "\n".join(lines) + more(len(r)) if r else "No reminders set."
    usage = "Write the time, then \"to\", then what, e.g.\n/remind tomorrow 6pm to call Dad\n/remind in 30 minutes to check the oven"
    m = re.match(r"(?:me\s+)?(.+?)(?:\s+to\s+|\s*:\s+|\s*\|\s*)(.+)$", arg, re.I | re.S)
    if not m:
        raise Problem(usage)
    try:
        api("pa", "POST", "/parse_time", {"text": m[1]})
    except Problem as e:
        raise Problem(f"{e}\n{usage}") from None
    r = api("pa", "POST", "/reminders", {"text": m[2].strip(), "when": m[1]})
    return f"⏰ {r['due_local']}: {r['text']}"


def today(arg: str, api) -> str:
    a, out = api("pa", "GET", "/agenda?days=1"), []
    try:
        cal = api("pa", "GET", "/calendar?day=today&days=1")
        events = [f"• {e['time']}: {e['title']}" for e in cal["events"]] if cal["connected"] else ["• (not connected)"]
    except (Problem, OSError):
        events = ["• (calendar could not be read)"]
    for name, lines in (("📅 Calendar", events), ("⚠️ Overdue", [task_line(t) for t in a["overdue"]]), ("📌 Today", [task_line(t) for t in a["today"]]),
                        ("🔜 Tomorrow", [task_line(t) for t in a["next_1_days"]])):
        if lines:
            out.append(name + "\n" + "\n".join(lines[:SHOWN]) + more(len(lines)))
    return "\n\n".join(out) or "Nothing is due today or tomorrow, and your calendar is empty."


def note(arg: str, api) -> str:
    if not arg:
        r = api("pa", "GET", "/inbox?limit=10")["items"]
        return "Latest notes:\n" + "\n".join(f"• {i['text'][:150]}" for i in r) if r else "No notes yet. Add one: /note idea for my thesis"
    api("pa", "POST", "/inbox", {"text": arg})
    return "📝 Saved."


def spent(arg: str, api) -> str:
    if not arg:
        r = api("pa", "GET", "/expenses/summary?period=month")
        return f"This month: ₹{r['total']:g}" + "".join(f"\n• {c['category']}: ₹{c['total']:g}" for c in r["by_category"])
    m = re.match(r"(?:₹|rs\.?\s*)?(\d[\d,]*(?:\.\d+)?)\s*(.*)$", arg, re.I | re.S)
    if not m:
        raise Problem("Write the amount first, e.g. /spent 120 food lunch")
    first, _, rest = m[2].partition(" ")
    known = first.lower() in CATEGORIES
    r = api("pa", "POST", "/expenses", {"amount": float(m[1].replace(",", "")), "category": first.lower() if known else "other",
                                        "note": (rest if known else m[2]).strip()})
    return f"💸 ₹{r['amount']:g} ({r['category']}) saved. This month: ₹{r['month_total']:g}"


def apps(arg: str, api) -> str:
    r = api("pa", "GET", "/applications?active_only=True")
    want = arg.casefold()
    found = [a for a in r["applications"] if want in f"{a['company']} {a['role']} {a['status']}".casefold()]
    if not found:
        return f"No application matches \"{arg}\"." if arg else "No applications tracked."
    return f"Applications ({len(found)}):\n" + "\n".join(
        f"• {a['company']}: {a['status']}" + (f", next: {a['next_step']}" if a["next_step"] else "") for a in found[:40])


HELP = """These go straight to the right place. Anything without a / is normal chat.

🤖 Agent team (takes minutes)
/team <anything>: the team works out what to do
/research <question>: report with sources
/quick <question>: short research
/deep <question>: thorough research
/compare <A and B>: comparison with sources
/write <what>: a post or article draft
/build <what>: a code change; you approve the plan first
/dayplan: a plan for the rest of today
/goals or /goals 12: progress
/result 12: read the report
/pausegoal, /resumegoal, /cancelgoal 12

📋 Assistant (instant)
/today: calendar and what is due
/todo: list · /todo essay by Friday: add
/done 7: finish task 7
/remind: list · /remind tomorrow 6pm to call Dad
/note: list · /note <text>: save
/spent: this month · /spent 120 food lunch
/apps: university applications · /apps munich

Approvals are only on the dashboard."""

COMMANDS = {
    # name: (what it does, hint, menu text). Hints use [ ]: Hermes leaves commands with a required <argument> out of Telegram's menu.
    "team": (start("auto", "standard", "/team compare two laptops for machine learning"), "[goal]", "Give a goal to the agent team"),
    "research": (start("research", "standard", "/research small language models for coding"), "[question]", "Team: research with sources"),
    "quick": (start("research", "quick", "/quick what is retrieval augmented generation"), "[question]", "Team: short research"),
    "deep": (start("research", "deep", "/deep reasoning in small language models"), "[question]", "Team: thorough research"),
    "compare": (start("research", "standard", "/compare TUM and RWTH for an AI master's", "Compare "), "[A and B]", "Team: comparison with sources"),
    "write": (start("content", "standard", "/write a LinkedIn post about my project", "Write "), "[what]", "Team: draft a post or article"),
    "build": (start("build", "standard", "/build a page that lists overdue tasks"), "[what]", "Team: code change, you approve the plan"),
    "dayplan": (lambda arg, api: start("day_plan", "standard", "")(arg or "Plan the rest of my day", api), "[wishes]", "Team: plan the rest of today"),
    "goals": (goals, "[number]", "Team: progress of goals"),
    "result": (result, "[number]", "Team: read a finished report"),
    "pausegoal": (control("pause", "⏸ Paused"), "[number]", "Team: pause a goal"),
    "resumegoal": (control("resume", "▶️ Resumed"), "[number]", "Team: resume a goal"),
    "cancelgoal": (control("cancel", "🛑 Cancelled"), "[number]", "Team: cancel a goal for good"),
    "today": (today, "", "Calendar and what is due"),
    "todo": (todo, "[task by Friday]", "List or add tasks"),
    "done": (done, "[number]", "Finish a task"),
    "remind": (remind, "[time to do something]", "List or set reminders"),
    "note": (note, "[text]", "List or save notes"),
    "spent": (spent, "[120 food lunch]", "Month total or add an expense"),
    "apps": (apps, "[search]", "University applications"),
    "atlas": (lambda arg, api: HELP, "", "All ATLAS commands with examples"),
}


def handler(name: str, api=call):
    run = COMMANDS[name][0]

    def handle(raw_args: str = "") -> str:
        try:
            return run((raw_args or "").strip(), api)
        except Problem as e:
            return f"⚠️ {e}"
        except TimeoutError:                            # the request may have arrived: do not claim that nothing happened
            log.warning("/%s timed out", name)
            return "⚠️ No answer in time. It may still have been saved, so check before you send it again."
        except Exception as e:
            log.warning("/%s failed: %s", name, type(e).__name__)
            return "⚠️ That didn't work: the service did not answer properly. Check with /goals or /todo before you send it again."
    return handle


def register(ctx):
    for name, (_, hint, about) in COMMANDS.items():
        ctx.register_command(name, handler(name), description=about, args_hint=hint, busy_policy="dispatch")
