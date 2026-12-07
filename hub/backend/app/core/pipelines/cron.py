"""Cron expressions for pipeline triggers (internal design notes E8).

Five fields — minute, hour, day of month, month, day of week — with ``*``,
lists, ranges, steps (``*/15``, ``1-5/2``, ``10/5``), month and weekday names
(``JAN``, ``MON``), 0 or 7 for Sunday, and the macros ``@hourly``, ``@daily``
(``@midnight``), ``@weekly``, ``@monthly``, ``@yearly`` (``@annually``).
As in classic cron, when both day fields are restricted a day matches either.

Times are wall-clock times in an IANA time zone (R17); fire times are
returned as aware UTC datetimes. Around DST changes:

* a wall time skipped by the spring change fires one hour later in wall
  time, at the instant the clock would have shown it with the old offset —
  the run is not lost;
* a wall time repeated by the autumn change fires once, at its first
  occurrence.

No dependency: ``zoneinfo`` with the system tz database (``tzdata`` in the
image).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterator, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# A schedule must leave at least this much between two fires: a trigger runs
# paid work without a person, every minute is a mistake rather than a plan.
MIN_INTERVAL = timedelta(minutes=5)
# How far ahead to look for the next fire; 8 years covers 29 February.
_HORIZON_DAYS = 366 * 8

_MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
_MONTHS = {n: i + 1 for i, n in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
)}
_DAYS = {n: i for i, n in enumerate(["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"])}
_FIELDS = (
    # name, low, high, names
    ("minute", 0, 59, None),
    ("hour", 0, 23, None),
    ("day of month", 1, 31, None),
    ("month", 1, 12, _MONTHS),
    ("day of week", 0, 7, _DAYS),
)


class CronError(ValueError):
    """The expression or the time zone is not valid."""


@dataclass(frozen=True)
class CronSchedule:
    expression: str
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    days_restricted: bool
    weekdays_restricted: bool

    def day_matches(self, d: date) -> bool:
        if d.month not in self.months:
            return False
        dom = d.day in self.days
        dow = (d.isoweekday() % 7) in self.weekdays
        if self.days_restricted and self.weekdays_restricted:
            return dom or dow
        return dom and dow


def _value(token: str, low: int, high: int, names: Optional[dict], field: str) -> int:
    t = token.strip().upper()
    if names and t in names:
        return names[t]
    if not t.isdigit():
        raise CronError(f"{field}: '{token}' is not a number")
    v = int(t)
    if not low <= v <= high:
        raise CronError(f"{field}: {v} is out of range {low}-{high}")
    return v


def _field(text: str, low: int, high: int, names: Optional[dict], field: str) -> tuple[set[int], bool]:
    """Parse one field; return its values and whether it restricts anything."""
    values: set[int] = set()
    # As in Vixie cron: a field starting with "*" (also "*/2") does not
    # restrict the day for the either-day rule.
    restricted = not text.strip().startswith(("*", "?"))
    for part in text.split(","):
        if not part:
            raise CronError(f"{field}: empty list item")
        step = 1
        stepped = "/" in part
        if stepped:
            part, step_text = part.split("/", 1)
            if not step_text.isdigit() or int(step_text) < 1:
                raise CronError(f"{field}: bad step '{step_text}'")
            step = int(step_text)
        if part in ("*", "?"):
            start, end = low, high
        elif "-" in part:
            a, b = part.split("-", 1)
            start = _value(a, low, high, names, field)
            end = _value(b, low, high, names, field)
            if start > end:
                raise CronError(f"{field}: range {part} goes backwards")
        else:
            start = _value(part, low, high, names, field)
            # "10/5" = from 10 to the end by 5.
            end = high if stepped else start
        values.update(range(start, end + 1, step))
    return values, restricted


def parse(expression: str) -> CronSchedule:
    if not isinstance(expression, str) or not expression.strip():
        raise CronError("the schedule is empty")
    text = " ".join(expression.split())
    text = _MACROS.get(text.lower(), text)
    parts = text.split(" ")
    if len(parts) != 5:
        raise CronError(
            "a schedule has 5 fields: minute hour day-of-month month day-of-week"
        )
    parsed = [
        _field(p, low, high, names, name)
        for p, (name, low, high, names) in zip(parts, _FIELDS)
    ]
    weekdays = {0 if d == 7 else d for d in parsed[4][0]}
    return CronSchedule(
        expression=" ".join(expression.split()),
        minutes=tuple(sorted(parsed[0][0])),
        hours=tuple(sorted(parsed[1][0])),
        days=frozenset(parsed[2][0]),
        months=frozenset(parsed[3][0]),
        weekdays=frozenset(weekdays),
        days_restricted=parsed[2][1],
        weekdays_restricted=parsed[4][1],
    )


def zone(name: Optional[str]) -> ZoneInfo:
    """The IANA zone *name*; empty means UTC."""
    if not name:
        return ZoneInfo("UTC")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise CronError(f"unknown time zone '{name}'")


def _instant(day: date, hour: int, minute: int, tz: ZoneInfo) -> datetime:
    # fold=0: a repeated wall time is its first occurrence; a skipped one is
    # read with the offset before the change (= one hour later in new time).
    return datetime.combine(day, time(hour, minute), tzinfo=tz).astimezone(timezone.utc)


def next_after(schedule: CronSchedule, after: datetime, tz: ZoneInfo) -> Optional[datetime]:
    """The first fire strictly after *after* (aware), as UTC; None if never."""
    if after.tzinfo is None:
        after = after.replace(tzinfo=timezone.utc)
    after = after.astimezone(timezone.utc)
    # Start a day early: a skipped wall time of the previous day may land
    # after *after*.
    day = after.astimezone(tz).date() - timedelta(days=1)
    for _ in range(_HORIZON_DAYS):
        if schedule.day_matches(day):
            best: Optional[datetime] = None
            for h in schedule.hours:
                for m in schedule.minutes:
                    at = _instant(day, h, m, tz)
                    if at > after and (best is None or at < best):
                        best = at
            if best is not None:
                return best
        day += timedelta(days=1)
    return None


def upcoming(schedule: CronSchedule, after: datetime, tz: ZoneInfo, count: int) -> list[datetime]:
    out: list[datetime] = []
    at = after
    for _ in range(count):
        nxt = next_after(schedule, at, tz)
        if nxt is None:
            break
        out.append(nxt)
        at = nxt
    return out


def iter_fires(schedule: CronSchedule, after: datetime, tz: ZoneInfo) -> Iterator[datetime]:
    at = after
    while True:
        nxt = next_after(schedule, at, tz)
        if nxt is None:
            return
        yield nxt
        at = nxt


def check(expression: str, tz_name: Optional[str], now: datetime) -> tuple[CronSchedule, ZoneInfo]:
    """Parse and vet a schedule for saving; raise :class:`CronError`."""
    schedule = parse(expression)
    tz = zone(tz_name)
    fires = upcoming(schedule, now, tz, 12)
    if not fires:
        raise CronError("this schedule never fires")
    for a, b in zip(fires, fires[1:]):
        if b - a < MIN_INTERVAL:
            raise CronError(
                f"runs must be at least {int(MIN_INTERVAL.total_seconds() // 60)} minutes apart"
            )
    return schedule, tz
