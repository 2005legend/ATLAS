"""Run Needle 3 over the eval set: propose calls only (complete()), never execute anything.

On VM 1:  CACTUS_TELEMETRY=0 /data/needle/.venv/bin/python needle_eval.py commands.json > needle_out.jsonl
"""
import json
import os
import sys
import time
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

os.environ.setdefault("CACTUS_TELEMETRY", "0")
import cactus  # noqa: E402


# The fast-path toolset: small, plain names, no shared prefixes (Needle 3 reads every tool in its prompt).
@cactus.tool
def task_add(title: str, due: str = ""):
    """Add one task to the to-do list.

    Args:
        title: what needs doing
        due: deadline as the user said it, e.g. "tomorrow 10am", "by Friday"
    """


@cactus.tool
def reminder_add(text: str, when: str, repeat: Literal["none", "daily", "weekdays", "weekly", "monthly"] = "none"):
    """Send the user a reminder message at a time.

    Args:
        text: what to remind about
        when: the time, e.g. "tomorrow 9am", "in 30 minutes"
        repeat: how often it repeats
    """


@cactus.tool
def expense_add(amount: float, note: str = ""):
    """Log money the user spent, in rupees.

    Args:
        amount: rupees spent
        note: what it was for
    """


@cactus.tool
def idea_add(text: str):
    """Save an idea the user had.

    Args:
        text: the idea in the user's words
    """


@cactus.tool
def note_add(text: str):
    """Save a note, link, command or fact for later.

    Args:
        text: the note in the user's words
    """


@cactus.tool
def habit_checkin(habit: str):
    """Record that the user did one of their habits today.

    Args:
        habit: the habit's name, e.g. "DSA", "gym"
    """


@cactus.tool
def focus_start(topic: str, minutes: int = 25):
    """Start a timed focus session.

    Args:
        topic: what the user will work on
        minutes: session length
    """


@cactus.tool
def focus_stop():
    """Stop the running focus session."""


TOOLS = [task_add, reminder_add, expense_add, idea_add, note_add, habit_checkin, focus_start, focus_stop]


def main(path: str) -> None:
    items = json.load(open(path, encoding="utf-8"))
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    system = f"date: {now:%Y-%m-%d %a %H:%M}; locale: en-IN; user: student in India, amounts are rupees"
    t = time.time()
    agent = cactus.Cactus(tools=TOOLS, system=system)
    print(f"loaded in {time.time() - t:.1f}s; now={now:%Y-%m-%d %H:%M}", file=sys.stderr)
    for i, it in enumerate(items):
        agent.reset()
        t = time.time()
        r = agent.complete(it["text"])
        ms = (time.time() - t) * 1000
        print(json.dumps({"i": i, "calls": r.get("function_calls") or [], "suppressed": r.get("suppressed_calls") or [],
                          "confidence": r.get("confidence"), "ungrounded": (r.get("validation") or {}).get("ungrounded"),
                          "reasoning": r.get("reasoning"), "ms": round(ms, 1), "now": now.isoformat()}, ensure_ascii=False),
              flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
