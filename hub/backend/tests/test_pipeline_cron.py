"""Cron schedules of pipeline triggers (internal design notes E8)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.core.pipelines import cron

UTC = timezone.utc


def _utc(*a) -> datetime:
    return datetime(*a, tzinfo=UTC)


def _next(expr: str, after: datetime, tz: str = "UTC") -> datetime:
    return cron.next_after(cron.parse(expr), after, cron.zone(tz))


def test_parse_fields_lists_ranges_steps_names():
    s = cron.parse("*/15 9-17/4 1,15 JAN-MAR mon-fri")
    assert s.minutes == (0, 15, 30, 45)
    assert s.hours == (9, 13, 17)
    assert s.days == {1, 15}
    assert s.months == {1, 2, 3}
    assert s.weekdays == {1, 2, 3, 4, 5}
    assert cron.parse("10/20 * * * *").minutes == (10, 30, 50)
    assert cron.parse("5,10/25 * * * *").minutes == (5, 10, 35)
    assert cron.parse("0 0 * * 7").weekdays == {0}
    daily = cron.parse("@daily")
    assert (daily.minutes, daily.hours, daily.days_restricted) == ((0,), (0,), False)


@pytest.mark.parametrize("expr, needle", [
    ("", "empty"),
    ("* * * *", "5 fields"),
    ("60 * * * *", "out of range"),
    ("* 24 * * *", "out of range"),
    ("* * 0 * *", "out of range"),
    ("* * * 13 *", "out of range"),
    ("5-1 * * * *", "backwards"),
    ("*/0 * * * *", "bad step"),
    ("x * * * *", "not a number"),
    ("1,,2 * * * *", "empty list item"),
])
def test_parse_errors(expr, needle):
    with pytest.raises(cron.CronError) as e:
        cron.parse(expr)
    assert needle in str(e.value)


def test_unknown_zone():
    with pytest.raises(cron.CronError):
        cron.zone("Mars/Olympus")
    assert str(cron.zone(None)) == "UTC"


def test_next_in_utc_is_strictly_after():
    assert _next("0 9 * * *", _utc(2026, 12, 6, 8, 59)) == _utc(2026, 12, 6, 9, 0)
    assert _next("0 9 * * *", _utc(2026, 12, 6, 9, 0)) == _utc(2026, 12, 7, 9, 0)
    assert _next("30 * * * *", _utc(2026, 12, 6, 9, 30, 30)) == _utc(2026, 12, 6, 10, 30)


def test_next_in_zone_returns_utc():
    # Moscow is UTC+3 all year.
    assert _next("0 9 * * *", _utc(2026, 12, 6, 7, 0), "Europe/Moscow") == _utc(2026, 12, 7, 6, 0)
    assert _next("0 9 * * *", _utc(2026, 12, 6, 5, 0), "Europe/Moscow") == _utc(2026, 12, 6, 6, 0)


def test_weekday_and_month_day_rules():
    # 2026-12-06 is a Sunday.
    assert _next("0 9 * * 1-5", _utc(2026, 12, 6, 0, 0)) == _utc(2026, 12, 7, 9, 0)
    # Both day fields restricted: either matches (the 1st, or a Friday).
    assert _next("0 0 1 * 5", _utc(2026, 12, 6, 0, 0)) == _utc(2026, 12, 11, 0, 0)
    # Only day of month restricted: weekday "*" does not widen it.
    assert _next("0 0 1 * *", _utc(2026, 12, 6, 0, 0)) == _utc(2027, 1, 1, 0, 0)
    assert _next("0 0 29 2 *", _utc(2026, 12, 6)) == _utc(2028, 2, 29, 0, 0)
    assert cron.next_after(cron.parse("0 0 31 2 *"), _utc(2026, 12, 6), cron.zone("UTC")) is None


def test_dst_spring_forward_fires_once_an_hour_later():
    # Berlin: 2027-03-28 02:00 CET → 03:00 CEST; 02:30 does not exist.
    at = _next("30 2 * * *", _utc(2027, 3, 27, 12, 0), "Europe/Berlin")
    assert at == _utc(2027, 3, 28, 1, 30)  # 03:30 CEST
    after = _next("30 2 * * *", at, "Europe/Berlin")
    assert after == _utc(2027, 3, 29, 0, 30)  # 02:30 CEST next day


def test_dst_fall_back_fires_once():
    # Berlin: 2026-10-25 03:00 CEST → 02:00 CET; 02:30 happens twice.
    first = _next("30 2 * * *", _utc(2026, 10, 24, 12, 0), "Europe/Berlin")
    assert first == _utc(2026, 10, 25, 0, 30)  # 02:30 CEST, the first one
    assert _next("30 2 * * *", first, "Europe/Berlin") == _utc(2026, 10, 26, 1, 30)
    # Daily 09:00 keeps 09:00 wall time across the change.
    assert _next("0 9 * * *", _utc(2026, 10, 25, 0, 0), "Europe/Berlin") == _utc(2026, 10, 25, 8, 0)
    assert _next("0 9 * * *", _utc(2026, 10, 24, 0, 0), "Europe/Berlin") == _utc(2026, 10, 24, 7, 0)


def test_upcoming_and_check():
    now = _utc(2026, 12, 6, 10, 2)
    fires = cron.upcoming(cron.parse("*/30 * * * *"), now, cron.zone("UTC"), 5)
    assert fires == [_utc(2026, 12, 6, 10, 30), _utc(2026, 12, 6, 11, 0), _utc(2026, 12, 6, 11, 30),
                     _utc(2026, 12, 6, 12, 0), _utc(2026, 12, 6, 12, 30)]
    cron.check("*/5 * * * *", "UTC", now)
    with pytest.raises(cron.CronError, match="5 minutes apart"):
        cron.check("* * * * *", "UTC", now)
    with pytest.raises(cron.CronError, match="5 minutes apart"):
        cron.check("0,1 9 * * *", "UTC", now)
    with pytest.raises(cron.CronError, match="never fires"):
        cron.check("0 0 30 2 *", "UTC", now)
    with pytest.raises(cron.CronError, match="time zone"):
        cron.check("0 9 * * *", "Nowhere/Land", now)
