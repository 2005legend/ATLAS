"""Day filtering of reminders (the MCP server itself is replaced by a stub)."""
import sys
import types
from datetime import date

fast = types.ModuleType("mcp.server.fastmcp")
fast.FastMCP = lambda name: types.SimpleNamespace(tool=lambda: (lambda f: f), run=lambda: None,
                                                  _tool_manager=types.SimpleNamespace(list_tools=lambda: []))
sys.modules.setdefault("mcp", types.ModuleType("mcp"))
sys.modules.setdefault("mcp.server", types.ModuleType("mcp.server"))
sys.modules["mcp.server.fastmcp"] = fast
import pa_mcp  # noqa: E402

R = [{"id": f"r{i}", "text": t, "due_utc": d, "repeat": p} for i, (t, d, p) in enumerate((
    ("german", "2026-12-25T11:00:00.000Z", "daily"), ("check", "2026-12-26T03:30:00.000Z", "weekly"), ("once", "2026-12-26T05:30:00.000Z", "none"),
    ("work", "2026-12-25T04:30:00.000Z", "weekdays"), ("review", "2027-01-01T03:30:00.000Z", "weekly"), ("rent", "2027-01-01T02:30:00.000Z", "monthly")))]


def names(*day):
    return [x["text"] for x in pa_mcp._for_day(R, date(*day))["reminders"]]


def test_each_day_gets_its_own_and_repeating_reminders():
    assert names(2026, 12, 25) == ["work", "german"]
    assert names(2026, 12, 26) == ["check", "once", "german"]            # daily counts, weekday job does not (Saturday)
    assert names(2027, 1, 1) == ["rent", "review", "work", "german"]
    assert names(2027, 1, 2) == ["check", "german"] and names(2027, 2, 1) == ["rent", "work", "german"]


def test_day_is_parsed_by_the_service_and_errors_pass_through(monkeypatch):
    monkeypatch.setattr(pa_mcp, "_call", lambda m, p, b=None, query=None: {"utc": "2026-12-26T18:29:00Z"} if p == "/parse_time" else {"reminders": R})
    assert pa_mcp.reminder_list(day="tomorrow")["day"] == "Sat 26 Dec 2026"
    monkeypatch.setattr(pa_mcp, "_call", lambda *a, **k: {"ok": False, "detail": "bad day"})
    assert pa_mcp.reminder_list(day="blah")["detail"] == "bad day"
