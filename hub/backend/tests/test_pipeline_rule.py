"""Calendar rules of pipeline triggers (internal design notes E10)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app.core.pipelines import cron, rule

UTC = timezone.utc


def _utc(*a) -> datetime:
    return datetime(*a, tzinfo=UTC)


def _fires(raw: dict, after: datetime, n: int, tz: str = "UTC") -> list[datetime]:
    z = ZoneInfo(tz)
    return rule.upcoming(rule.parse(raw), after, z, n)


def _local(fires, tz: str = "UTC") -> list[str]:
    z = ZoneInfo(tz)
    return [f.astimezone(z).strftime("%Y-%m-%d %a %H:%M") for f in fires]


def test_daily_every_three_days_from_start():
    r = {"freq": "daily", "interval": 3, "times": ["09:00"], "start": "2026-12-01"}
    assert _local(_fires(r, _utc(2026, 12, 5), 3)) == [
        "2026-12-07 Mon 09:00", "2026-12-10 Thu 09:00", "2026-12-13 Sun 09:00",
    ]


def test_daily_several_times_and_weekday_filter():
    r = {"freq": "daily", "times": ["18:00", "09:00"], "weekdays": ["MO", "FR"], "start": "2026-12-01"}
    assert _local(_fires(r, _utc(2026, 12, 4, 10), 4)) == [
        "2026-12-04 Fri 18:00", "2026-12-07 Mon 09:00", "2026-12-07 Mon 18:00", "2026-12-11 Fri 09:00",
    ]


def test_weekly_every_two_weeks_across_new_year():
    # Start on a Thursday: the step counts Monday-weeks, so the week of the
    # start is "on" even for its Tuesday that is before the start.
    r = {"freq": "weekly", "interval": 2, "weekdays": ["TU"], "times": ["10:00"], "start": "2026-12-17"}
    assert _local(_fires(r, _utc(2026, 12, 1), 4)) == [
        "2026-12-29 Tue 10:00", "2027-01-12 Tue 10:00", "2027-01-26 Tue 10:00", "2027-02-09 Tue 10:00",
    ]


def test_monthly_days_31_and_last():
    r = {"freq": "monthly", "monthly": {"days": [31, -1]}, "times": ["08:00"], "start": "2027-01-01"}
    assert _local(_fires(r, _utc(2027, 1, 1), 4)) == [
        "2027-01-31 Sun 08:00", "2027-02-28 Sun 08:00", "2027-03-31 Wed 08:00", "2027-04-30 Fri 08:00",
    ]


def test_monthly_nth_and_last_weekday():
    second_fri = {"freq": "monthly", "monthly": {"nth": 2, "weekday": "FR"}, "times": ["12:00"],
                  "start": "2027-01-01"}
    assert _local(_fires(second_fri, _utc(2027, 1, 1), 3)) == [
        "2027-01-08 Fri 12:00", "2027-02-12 Fri 12:00", "2027-03-12 Fri 12:00",
    ]
    # March 2027 has five Mondays, February four.
    last_mon = {"freq": "monthly", "monthly": {"nth": -1, "weekday": "MO"}, "times": ["12:00"],
                "start": "2027-02-01"}
    assert _local(_fires(last_mon, _utc(2027, 2, 1), 2)) == [
        "2027-02-22 Mon 12:00", "2027-03-29 Mon 12:00",
    ]


def test_monthly_last_workday_and_interval():
    # Jan 2027 ends on Sunday 31 → Friday 29; every 2 months from January.
    r = {"freq": "monthly", "interval": 2, "monthly": {"last_workday": True}, "times": ["17:00"],
         "start": "2027-01-01"}
    assert _local(_fires(r, _utc(2027, 1, 1), 3)) == [
        "2027-01-29 Fri 17:00", "2027-03-31 Wed 17:00", "2027-05-31 Mon 17:00",
    ]


def test_hourly_step_window_and_weekdays():
    r = {"freq": "hourly", "interval": 3, "minute": 15, "window": {"from": "09:00", "to": "18:00"},
         "weekdays": ["MO", "TU", "WE", "TH", "FR"], "start": "2026-12-01"}
    assert _local(_fires(r, _utc(2026, 12, 4, 13), 5)) == [
        "2026-12-04 Fri 15:15", "2026-12-07 Mon 09:15", "2026-12-07 Mon 12:15",
        "2026-12-07 Mon 15:15", "2026-12-08 Tue 09:15",
    ]
    assert rule.parse({"freq": "hourly", "interval": 5, "start": "2026-01-01"}).times_of_day() == (
        (0, 0), (5, 0), (10, 0), (15, 0), (20, 0),
    )


def test_until_is_inclusive_and_ends():
    r = {"freq": "daily", "times": ["09:00"], "start": "2026-12-01", "until": "2026-12-03"}
    assert _local(_fires(r, _utc(2026, 11, 1), 5)) == [
        "2026-12-01 Tue 09:00", "2026-12-02 Wed 09:00", "2026-12-03 Thu 09:00",
    ]


def test_normalize_fills_start_and_turns_count_into_until():
    tz = ZoneInfo("Europe/Moscow")
    now = _utc(2026, 12, 7, 22)  # already 8 December in Moscow
    out = rule.normalize({"freq": "weekly", "weekdays": ["fr", "MO"], "times": ["9:30"], "count": 3}, tz, now)
    assert out == {"freq": "weekly", "interval": 1, "times": ["09:30"], "weekdays": ["MO", "FR"],
                   "start": "2026-12-08", "until": "2026-12-18", "count": 3}
    # Saved again (both fields present): the count wins, same result.
    assert rule.normalize(out, tz, now) == out


def test_dst_spring_forward_and_fall_back():
    tz = "Europe/Berlin"
    gap = {"freq": "daily", "times": ["02:30"], "start": "2027-03-27"}
    assert _local(_fires(gap, _utc(2027, 3, 26, 12), 3, tz), tz) == [
        "2027-03-27 Sat 02:30", "2027-03-28 Sun 03:30", "2027-03-29 Mon 02:30",
    ]
    repeat = {"freq": "daily", "times": ["02:30"], "start": "2026-10-24"}
    fires = _fires(repeat, _utc(2026, 10, 24, 12), 2, tz)
    assert _local(fires, tz) == ["2026-10-25 Sun 02:30", "2026-10-26 Mon 02:30"]
    assert fires[0] == _utc(2026, 10, 25, 0, 30)  # first occurrence (CEST)
    ny = {"freq": "weekly", "weekdays": ["SU"], "times": ["09:00"], "start": "2027-03-01"}
    assert [f.hour for f in _fires(ny, _utc(2027, 3, 1), 2, "America/New_York")] == [14, 13]


@pytest.mark.parametrize("raw, needle", [
    ("x", "object"),
    ({"freq": "yearly", "start": "2026-01-01"}, "freq"),
    ({"freq": "daily", "start": "2026-01-01"}, "times"),
    ({"freq": "daily", "times": ["25:00"], "start": "2026-01-01"}, "HH:MM"),
    ({"freq": "weekly", "times": ["09:00"], "start": "2026-01-01"}, "weekday"),
    ({"freq": "weekly", "weekdays": ["XX"], "times": ["09:00"], "start": "2026-01-01"}, "weekday"),
    ({"freq": "monthly", "times": ["09:00"], "start": "2026-01-01"}, "monthly"),
    ({"freq": "monthly", "monthly": {"days": [0]}, "times": ["09:00"], "start": "2026-01-01"}, "1-31"),
    ({"freq": "monthly", "monthly": {"nth": 5, "weekday": "FR"}, "times": ["09:00"], "start": "2026-01-01"},
     "out of range"),
    ({"freq": "monthly", "monthly": {"days": [1], "last_workday": True}, "times": ["09:00"],
      "start": "2026-01-01"}, "exactly one"),
    ({"freq": "daily", "interval": 0, "times": ["09:00"], "start": "2026-01-01"}, "interval"),
    ({"freq": "hourly", "times": ["09:00"], "start": "2026-01-01"}, "minute"),
    ({"freq": "hourly", "window": {"from": "10:10", "to": "10:50"}, "start": "2026-01-01"}, "window"),
    ({"freq": "daily", "times": ["09:00"], "window": {"from": "09:00", "to": "10:00"},
      "start": "2026-01-01"}, "hourly"),
    ({"freq": "daily", "times": ["09:00"], "start": "2026-02-30"}, "date"),
    ({"freq": "daily", "times": ["09:00"], "start": "2026-02-02", "until": "2026-02-01"}, "before"),
    ({"freq": "daily", "times": ["09:00"], "start": "2026-01-01", "hour": 3}, "unknown"),
])
def test_parse_errors(raw, needle):
    with pytest.raises(rule.RuleError) as exc:
        rule.parse(raw)
    assert needle in str(exc.value)
    assert isinstance(exc.value, cron.CronError)


def test_check_rejects_ended_and_too_frequent():
    now = _utc(2026, 12, 7)
    with pytest.raises(rule.RuleError, match="never fires"):
        rule.check({"freq": "daily", "times": ["09:00"], "start": "2026-01-01", "until": "2026-02-01"},
                   "UTC", now)
    with pytest.raises(rule.RuleError, match="5 minutes"):
        rule.check({"freq": "daily", "times": ["09:00", "09:02"]}, "UTC", now)
    data, r, tz = rule.check({"freq": "daily", "times": ["09:00"]}, "Asia/Tokyo", now)
    assert data["start"] == "2026-12-07" and r.start == date(2026, 12, 7) and str(tz) == "Asia/Tokyo"


def test_describe_and_rrule():
    data = {"freq": "weekly", "interval": 2, "weekdays": ["TU"], "times": ["10:00"],
            "start": "2026-12-08", "until": "2027-06-30"}
    assert rule.describe(data) == "every 2 weeks on TU at 10:00 from 2026-12-08 until 2027-06-30"
    assert rule.to_rrule(data) == "FREQ=WEEKLY;INTERVAL=2;BYDAY=TU;BYHOUR=10;BYMINUTE=0;UNTIL=20270630T235959"
    lw = {"freq": "monthly", "monthly": {"last_workday": True}, "times": ["17:00"], "start": "2027-01-01"}
    assert rule.to_rrule(lw) == "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;BYHOUR=17;BYMINUTE=0"
    assert rule.to_rrule({"freq": "daily", "times": ["09:00", "18:30"], "start": "2027-01-01"}) is None
