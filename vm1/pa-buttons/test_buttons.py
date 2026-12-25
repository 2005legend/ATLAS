"""Taps on reminder buttons. Run with Hermes's own Python so the real Telegram library is used:  python -m pytest test_buttons.py"""
import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace as N

import pytest

spec = importlib.util.spec_from_file_location("pa_buttons", Path(__file__).with_name("__init__.py"))
pb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pb)
MSG = "⏰ Reminder: Submit essay\n[#r0000000a]"


class Api:
    def __init__(self, tasks=(), fail=False):
        self.tasks, self.fail, self.calls = list(tasks), fail, []

    def __call__(self, method, path, body=None):
        if self.fail:
            raise OSError
        self.calls.append((method, path.split("?")[0], body))
        return {"tasks": self.tasks} if method == "GET" else {"due_local": "Fri 25 Dec 19:30"}


def test_done_finishes_only_a_task_with_exactly_this_title():
    api = Api([{"id": 7, "title": "submit essay", "status": "open"}, {"id": 8, "title": "Submit essay draft", "status": "open"}])
    assert "Task #7" in pb.act("pa:done:r0000000a", MSG, api) and api.calls[-1] == ("POST", "/tasks/7/done", {})
    late = MSG.replace("essay\n", "essay (late: was due Fri 25 Dec 10:00)\n")
    assert "Task #7" in pb.act("pa:done:r0000000a", late, api)


@pytest.mark.parametrize("tasks", [[], [{"id": 8, "title": "Submit essay draft", "status": "open"}], [{"id": i, "title": "Submit essay", "status": "open"} for i in (1, 2)]])
def test_done_leaves_uncertain_tasks_alone(tasks):
    api = Api(tasks)
    assert pb.act("pa:done:r0000000a", MSG, api) == "✅ Done" and all(c[0] == "GET" for c in api.calls)


def test_postpone_and_repeating():
    api = Api()
    assert pb.act("pa:60:r0000000a", MSG, api).endswith("19:30") and api.calls == [("POST", "/reminders/r0000000a/snooze", {"minutes": 60})]
    api = Api()
    assert "next one" in pb.act("pa:doneR:r0000000a", MSG, api) and api.calls == []


def tap(monkeypatch, api, data="pa:60:r0000000a", allowed=True, edit_fails=False):
    ext = pytest.importorskip("telegram.ext")
    act = pb.act
    monkeypatch.setattr(pb, "act", lambda d, t: act(d, t, api))
    got, seen = [], {}

    async def answer(text=None, show_alert=False):
        seen.update(answer=text, alert=show_alert)

    async def edit(text, **k):
        if edit_fails:
            raise RuntimeError
        seen["edit"] = text
    pb.register(N(register_telegram_handler=lambda f: f(N(add_handler=lambda h, group: got.append((h, group))), N(_is_callback_user_authorized=lambda *a, **k: allowed))))
    (handler, group), = got
    assert group == -1 and handler.pattern.match(data) and not handler.pattern.match("mp:x") and not handler.pattern.match("pa:60:r1; x")
    q = N(data=data, from_user=N(id=1), message=N(chat=N(id=1, type="private"), message_id=5, text=MSG), answer=answer, edit_message_text=edit)
    with pytest.raises(ext.ApplicationHandlerStop):
        asyncio.run(handler.callback(N(callback_query=q), None))
    return seen


def test_a_tap_updates_the_message(monkeypatch):
    seen = tap(monkeypatch, Api())
    assert seen["edit"] == MSG + "\n\n⏰ Postponed to Fri 25 Dec 19:30" and not seen["alert"]


def test_a_stranger_changes_nothing(monkeypatch):
    api = Api()
    seen = tap(monkeypatch, api, allowed=False)
    assert seen["answer"] == "Not allowed" and "edit" not in seen and api.calls == []


def test_failure_keeps_the_buttons_and_says_so(monkeypatch):
    seen = tap(monkeypatch, Api(fail=True))
    assert seen["alert"] and "edit" not in seen


def test_done_but_message_not_updated_is_not_called_a_failure(monkeypatch):
    assert not tap(monkeypatch, Api(), edit_fails=True)["alert"]
