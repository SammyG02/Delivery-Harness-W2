"""19 Dec: records can give local times plus a time-zone NAME ("tz": "Europe/Dublin", or another zone) instead of
an offset in the timestamp. The app found the client's clock only from offsets like "-05:00", so a case at 02:30 UTC
for a New York order was counted on the next day. A cutoff ("too late to skip this week?") is judged on that clock."""
from datetime import datetime

from test_bug_sweep import app  # noqa: F401 (app is a fixture)

from harness.apphost import in_zone


def test_a_named_zone_on_the_order_sets_the_clients_clock(app):
    looked = [{"tool": "orders_get", "result": {"order": {"id": "LP-1", "tz": "America/New_York",
                                                          "delivered_at": "2026-03-07T19:00:00"}}}]
    # 02:30 UTC on the 10th is 22:30 on the 9th in New York: day 2, not day 3
    fact = next(f for f in app.case_facts(looked, "2026-03-10T02:30:00Z") if "is day" in f)
    assert "2026-03-07 is day 2 " in fact


def test_timezone_spelled_out_and_unknown_names_are_safe(app):
    looked = [{"tool": "orders_get", "result": {"order": {"timezone": "Asia/Tokyo", "delivered_at": "2026-03-09"}}}]
    assert "is day 1 " in next(f for f in app.case_facts(looked, "2026-03-09T16:00:00Z") if "is day" in f)
    bad = [{"tool": "orders_get", "result": {"order": {"tz": "Mars/Olympus", "delivered_at": "2026-03-09"}}}]
    assert "is day 0 " in next(f for f in app.case_facts(bad, "2026-03-09T16:00:00Z") if "is day" in f)


def test_in_zone_for_built_apps():
    now = in_zone("2026-03-10T02:30:00Z", "America/New_York")
    assert (now.year, now.month, now.day, now.hour) == (2026, 3, 9, 22)
    cutoff = in_zone("2026-03-09T23:00:00", "America/New_York")     # a local time with no offset stays local
    assert cutoff.hour == 23 and now < cutoff
    assert in_zone(datetime(2026, 3, 10, 2, 30), "Europe/Dublin").hour == 2
    assert in_zone("2026-03-10T02:30:00Z", "Not/AZone").utcoffset().total_seconds() == 0   # unknown name: UTC
    assert in_zone("2026-03-10T02:30:00Z", None).hour == 2
