"""python -m pytest test_commands.py   (needs nothing but pytest)"""
import importlib.util
from pathlib import Path
from types import SimpleNamespace as N

import pytest

spec = importlib.util.spec_from_file_location("atlas_commands", Path(__file__).with_name("__init__.py"))
ac = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ac)
GOAL = {"id": 13, "title": "T", "duplicate": False, "crew_running": True, "messages_on": True}
TASK = {"id": 7, "title": "essay", "due": "Fri", "overdue": False, "priority": "medium"}


class Api:
    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def __call__(self, service, method, path, body=None):
        self.calls.append((service, method, path, body))
        a = self.answers.get(path.split("?")[0].strip("/").split("/")[0], {})
        if isinstance(a, Exception):
            raise a
        return a


def run(name, arg="", **answers):
    api = Api(**answers)
    return ac.handler(name, api)(arg), api.calls


@pytest.mark.parametrize("name,kind,depth", [("team", "auto", "standard"), ("research", "research", "standard"), ("quick", "research", "quick"),
                                             ("deep", "research", "deep"), ("build", "build", "standard")])
def test_team_commands_start_the_right_kind(name, kind, depth):
    said, calls = run(name, "  deep learning\nfor X ", goals=GOAL)
    assert calls == [("team", "POST", "/goals", {"goal": "deep learning\nfor X", "kind": kind, "depth": depth})] and "Goal 13 started" in said


def test_compare_write_and_dayplan_add_their_words():
    assert run("compare", "A and B", goals=GOAL)[1][0][3]["goal"] == "Compare A and B"
    assert run("write", "a post", goals=GOAL)[1][0][3] == {"goal": "Write a post", "kind": "content", "depth": "standard"}
    assert run("dayplan", goals=GOAL)[1][0][3]["kind"] == "day_plan"


def test_start_is_honest():
    assert "already with" in run("team", "x y z", goals={**GOAL, "duplicate": True})[0]
    assert "switched off" in run("team", "x y z", goals={**GOAL, "crew_running": False})[0]
    assert "message" not in run("team", "x y z", goals={**GOAL, "messages_on": False})[0]


@pytest.mark.parametrize("name", ["team", "research", "quick", "deep", "compare", "write", "build", "result", "done", "cancelgoal", "pausegoal", "resumegoal"])
def test_empty_command_explains_itself_and_does_nothing(name):
    said, calls = run(name)
    assert f"/{name}" in said and calls == []


def test_goals_and_result():
    g = {"id": 12, "title": "Skin", "state": "awaiting_approval", "paused": 0, "tasks_done": 9, "tasks_total": 11, "error": None}
    one = {"goal": g, "result": None, "tasks": [{"agent": "argus", "title": "Review", "state": "running"}],
           "approvals": [{"state": "pending", "payload": {"title": "Report"}}, {"state": "approved", "payload": {"title": "Old"}}]}
    assert "12. Skin: needs your approval" in run("goals", goals={"goals": [g]})[0]
    said = run("goals", "#12", goals=one)[0]
    assert "9 of 11" in said and "Argus is working on: Review" in said and "Report" in said and "Old" not in said
    assert "no result yet" in run("result", "goal 12", goals=one)[0]
    assert run("result", "12", goals={**one, "result": "# Full"})[0] == "# Full"


def test_cancel_needs_one_clear_number_and_tells_the_truth():
    assert run("cancelgoal", "12 13")[1] == []
    assert "Cancelled goal 12" in run("cancelgoal", "12", goals={"state": "cancelled"})[0]
    assert "not cancelled" in run("cancelgoal", "12", goals={"state": "done"})[0]


def test_todo():
    assert run("todo", "Submit essay by Friday", tasks=TASK)[1][-1][3] == {"title": "Submit essay", "due": "Friday"}
    assert run("todo", "Read a book by Tolkien", tasks=TASK, parse_time=ac.Problem("no"))[1][-1][3] == {"title": "Read a book by Tolkien", "due": None}
    assert "7. essay (due Fri)" in run("todo", tasks={"count": 1, "tasks": [TASK]})[0]
    assert "and 5 more" in run("todo", tasks={"count": 25, "tasks": [TASK] * 25})[0]


@pytest.mark.parametrize("arg,when,text", [("tomorrow 6pm to call Dad", "tomorrow 6pm", "call Dad"), ("me in 30 minutes to go to bed", "in 30 minutes", "go to bed"),
                                           ("6:30pm: tea", "6:30pm", "tea"), ("friday | pay rent", "friday", "pay rent")])
def test_remind(arg, when, text):
    said, calls = run("remind", arg, reminders={"due_local": "Sat 18:00", "text": text})
    assert calls[-1][3] == {"text": text, "when": when} and said == f"⏰ Sat 18:00: {text}"


def test_remind_saves_nothing_when_the_time_is_unclear():
    said, calls = run("remind", "banana to call Dad", parse_time=ac.Problem("could not understand"))
    assert len(calls) == 1 and "/remind tomorrow" in said
    assert run("remind", "call Dad")[1] == []


def test_spent():
    saved = {"amount": 1200.0, "category": "food", "month_total": 1500}
    assert run("spent", "₹1,200 food lunch out", expenses=saved)[1][0][3] == {"amount": 1200.0, "category": "food", "note": "lunch out"}
    assert run("spent", "rs 50 pen", expenses=saved)[1][0][3] == {"amount": 50.0, "category": "other", "note": "pen"}
    assert run("spent", "lunch")[1] == []


def test_today_survives_a_broken_calendar():
    a = {"overdue": [{**TASK, "overdue": True}], "today": [], "next_1_days": []}
    said = run("today", agenda=a, calendar=OSError())[0]
    assert "was due Fri" in said and "could not be read" in said


def test_today_shows_events():
    a = {"overdue": [], "today": [], "next_1_days": []}
    event = {"day": "Sat 26 Dec", "time": "10:00-11:00", "title": "Class"}
    assert "• 10:00-11:00: Class" in run("today", agenda=a, calendar={"connected": True, "events": [event]})[0]
    assert "calendar is empty" in run("today", agenda=a, calendar={"connected": True, "events": []})[0]
    assert "not connected" in run("today", agenda=a, calendar={"connected": False, "events": []})[0]


def test_apps_search():
    a = {"applications": [{"company": "TU Munich", "role": "AI", "status": "saved", "next_step": ""}, {"company": "RWTH", "role": "AI", "status": "saved", "next_step": ""}]}
    assert "Munich" in run("apps", "munich", applications=a)[0] and "RWTH" not in run("apps", "munich", applications=a)[0]


def test_failures_are_plain_and_never_claim_success():
    assert run("done", "99", tasks=ac.Problem("no task 99"))[0] == "⚠️ no task 99"
    assert "may still have been saved" in run("team", "x y z", goals=TimeoutError())[0]
    assert "didn't work" in run("team", "x y z", goals=OSError())[0]


def test_registration_and_help_agree():
    got = []
    ac.register(N(register_command=lambda name, h, **k: got.append((name, k))))
    assert [n for n, _ in got] == list(ac.COMMANDS) and all(k["busy_policy"] == "dispatch" for _, k in got)
    assert all(f"/{n}" in ac.HELP for n in ac.COMMANDS if n != "atlas")
    assert not any("<" in k["args_hint"] for _, k in got)      # such commands are missing from Telegram's menu
