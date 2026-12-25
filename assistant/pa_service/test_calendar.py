"""Google Calendar reading: repeats, moved and cancelled events, time zones, and no address in any answer."""
from datetime import date
from zoneinfo import ZoneInfo

import calendar_ics as c

IST = ZoneInfo("Asia/Kolkata")
ev = lambda uid, *l: "BEGIN:VEVENT\r\nUID:" + uid + "\r\n" + "\r\n".join(l) + "\r\nEND:VEVENT\r\n"  # noqa: E731,E741
ICS = "BEGIN:VCALENDAR\r\n" + "".join((
    ev("a", "DTSTART:20261226T053000Z", "DTEND:20261226T063000Z", "SUMMARY:Doctor\\, checkup", "LOCATION:Clinic"),
    ev("b", "DTSTART;TZID=Asia/Kolkata:20261201T090000", "DTEND;TZID=Asia/Kolkata:20261201T100000", "RRULE:FREQ=WEEKLY;UNTIL=20270130T182959Z;BYDAY=TU,SA",
       "EXDATE;TZID=Asia/Kolkata:20270102T090000", "SUMMARY:ML class"),
    ev("b", "RECURRENCE-ID;TZID=Asia/Kolkata:20261229T090000", "DTSTART;TZID=Asia/Kolkata:20261229T140000", "DTEND;TZID=Asia/Kolkata:20261229T150000", "SUMMARY:ML class (moved)"),
    ev("d", "DTSTART;VALUE=DATE:20261225", "DTEND;VALUE=DATE:20261227", "SUMMARY:Trip"),
    ev("e", "DTSTART;VALUE=DATE:20001226", "DTEND;VALUE=DATE:20001227", "RRULE:FREQ=YEARLY", "SUMMARY:Birth\r\n day"),
    ev("f", "DTSTART;TZID=America/New_York:20261226T200000", "DTEND;TZID=America/New_York:20261226T210000", "SUMMARY:Call US"),
    ev("g", "DTSTART:20261226T080000Z", "DTEND:20261226T090000Z", "STATUS:CANCELLED", "SUMMARY:Gone"))) + "END:VCALENDAR"


def day(*d):
    return [(x["time"], x["title"]) for x in c.events(ICS, date(*d), date(*d), IST)]


def test_one_day_with_everything():
    assert day(2026, 12, 26) == [("all day", "Trip"), ("all day", "Birthday"), ("09:00-10:00", "ML class"), ("11:00-12:00", "Doctor, checkup")]
    assert day(2026, 12, 27) == [("06:30-07:30", "Call US")]          # evening in New York is next morning in India


def test_moved_cancelled_and_ended_repeats():
    assert day(2026, 12, 29) == [("14:00-15:00", "ML class (moved)")] and day(2027, 1, 2) == [] and day(2027, 1, 5) == [("09:00-10:00", "ML class")]
    assert day(2027, 2, 2) == []


def test_only_google_addresses_and_no_leak(tmp_path):
    f = tmp_path / "u"
    for text in ("", "https://evil.example/x.ics", "http://127.0.0.1:8100/secret"):
        f.write_text(text)
        try:
            c.urls(f)
            raise AssertionError("accepted")
        except c.NotReady as e:
            assert "evil" not in str(e) and "secret address" in str(e) or not text
    f.write_text(c.PREFIX + "me%40x/private-abc/basic.ics\n")
    assert len(c.urls(f)) == 1
