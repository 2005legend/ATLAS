"""Read-only Google Calendar through its private iCal address. The address works like a password: it lives in a 0600 file,
only https://calendar.google.com/calendar/ical/ addresses are fetched, and no error message ever contains it."""
from __future__ import annotations

import re
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

PREFIX, MAX_BYTES, KEEP_S = "https://calendar.google.com/calendar/ical/", 8_000_000, 300
_cache: dict[str, tuple[float, str]] = {}
_lock = threading.Lock()


class NotReady(Exception):
    """Not set up, or Google did not answer. The text is safe to show."""


def urls(file: Path) -> list[str]:
    try:
        found = [u.strip() for u in file.read_text(encoding="utf-8").split() if u.strip()]
    except OSError:
        found = []
    if not found:
        raise NotReady("Google Calendar is not connected yet")
    if any(not u.startswith(PREFIX) for u in found):
        raise NotReady("the saved calendar address is not a Google 'secret address in iCal format'")
    return found


def download(url: str) -> str:
    with _lock:
        if url in _cache and time.monotonic() - _cache[url][0] < KEEP_S:
            return _cache[url][1]
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "atlas-assistant/1.0"}), timeout=20) as r:
            text = r.read(MAX_BYTES).decode("utf-8", errors="replace")
    except OSError as e:
        code = getattr(e, "code", None)
        raise NotReady("Google refused the calendar address (was it reset?)" if code in (401, 403, 404) else
                       "Google Calendar did not answer") from None
    with _lock:
        _cache[url] = (time.monotonic(), text)
    return text


def _when(params: str, value: str, tz) -> tuple[datetime, bool]:
    if len(value) == 8:
        return datetime.strptime(value, "%Y%m%d"), True
    t = datetime.strptime(value.rstrip("Z"), "%Y%m%dT%H%M%S")
    if value.endswith("Z"):
        return t.replace(tzinfo=timezone.utc), False
    m = re.search(r'TZID="?([^;:"]+)', params)
    try:
        return t.replace(tzinfo=ZoneInfo(m[1]) if m else tz), False
    except (KeyError, ValueError):
        return t.replace(tzinfo=tz), False


def _text(v: str) -> str:
    return " ".join(re.sub(r"\\([,;\\])", r"\1", v.replace("\\n", " ").replace("\\N", " ")).split())[:200]


def events(ics: str, first: date, last: date, tz) -> list[dict]:
    """Every occurrence that touches first..last (local days), repeats expanded, moved and cancelled ones respected."""
    lo, hi = datetime.combine(first, datetime.min.time(), tz), datetime.combine(last + timedelta(days=1), datetime.min.time(), tz)
    single, repeating, moved = [], [], set()
    for block in re.sub(r"\r?\n[ \t]", "", ics).split("BEGIN:VEVENT")[1:]:
        p: dict[str, list[tuple[str, str]]] = {}
        for line in block.split("END:VEVENT")[0].split("BEGIN:VALARM")[0].splitlines():
            m = re.match(r'([A-Z-]+)((?:;[^:"]*(?:"[^"]*")?)*):(.*)', line)
            if m:
                p.setdefault(m[1], []).append((m[2], m[3]))
        if "DTSTART" not in p:
            continue
        try:
            start, whole = _when(*p["DTSTART"][0], tz)
            end = _when(*p["DTEND"][0], tz)[0] if "DTEND" in p else start + timedelta(days=1 if whole else 0)
        except ValueError:
            continue
        uid = p.get("UID", [("", "")])[0][1]
        e = {"title": _text(p.get("SUMMARY", [("", "(no title)")])[0][1]), "where": _text(p.get("LOCATION", [("", "")])[0][1]), "whole": whole}
        gone = p.get("STATUS", [("", "")])[0][1] == "CANCELLED"
        if "RECURRENCE-ID" in p:
            moved.add((uid, _when(*p["RECURRENCE-ID"][0], tz)[0]))
        if gone:
            continue
        (repeating if "RRULE" in p and "RECURRENCE-ID" not in p else single).append((uid, e, start, end - start, p))
    out = []

    def add(e, start, length):
        a = start.replace(tzinfo=tz) if e["whole"] else start.astimezone(tz)
        b = a + length
        if a < hi and (b > lo or (a >= lo and length == timedelta(0))):
            out.append((a, b, e))
    for _, e, start, length, _p in single:
        add(e, start, length)
    for uid, e, start, length, p in repeating:
        skip = {_when(par, v, tz)[0] for par, vs in p.get("EXDATE", []) for v in vs.split(",") if v}
        a, b = (lo - length).replace(tzinfo=None) if e["whole"] else lo - length, hi.replace(tzinfo=None) if e["whole"] else hi
        try:
            rule = rrulestr(p["RRULE"][0][1], dtstart=start)
            for n, t in enumerate(rule.xafter(a, inc=True)):
                if t >= b or n > 400:
                    break
                if t not in skip and (uid, t) not in moved:
                    add(e, t, length)
        except (ValueError, TypeError):
            continue
    out.sort(key=lambda x: (x[0], not x[2]["whole"], x[2]["title"]))
    return [{"day": f"{max(a, lo):%a %d %b}", "time": "all day" if e["whole"] else f"{a:%H:%M}-{b:%H:%M}", "title": e["title"],
             **({"where": e["where"]} if e["where"] else {})} for a, b, e in out[:100]]
