"""Calendar rules for pipeline triggers (internal design notes E10, R25–R30).

A rule is the part of RFC 5545 RRULE that a person sets in the schedule
builder and that cron cannot say: a step of N days / weeks / months counted
from a start date ("every 2 weeks on Tuesday"), the n-th or last weekday of
a month, the last working day, an end date or a number of runs. It is kept
as JSON in the trigger's ``config["rule"]`` next to (instead of) ``cron``
(R25)::

    {"freq": "hourly" | "daily" | "weekly" | "monthly",
     "interval": 2,                       # step, counted from start
     "times": ["09:00", "18:00"],         # daily / weekly / monthly
     "minute": 0,                         # hourly
     "window": {"from": "09:00", "to": "18:00"},   # hourly, optional
     "weekdays": ["MO", "WE"],            # weekly (required); hourly/daily filter
     "monthly": {"days": [1, 15, -1]}     # monthly: days of the month (-1 = last)
              | {"nth": 2, "weekday": "FR"}        # n-th weekday (-1 = last)
              | {"last_workday": true},            # last Mon–Fri (R29)
     "start": "2026-12-08",               # anchor of the step, first possible day
     "until": "2027-06-30",               # last possible day, inclusive
     "count": 10}                         # stop after N runs (→ until, R27)

Semantics:

* ``hourly`` fires in the hours ``h`` of a day where ``(h - base) % interval
  == 0`` (``base`` = the window's start hour, else 0), at ``minute``, inside
  the window when there is one — like ``M base-to/N * * *`` in cron; the step
  restarts every day.
* ``daily`` / ``weekly`` / ``monthly`` count days / Monday-weeks / months
  from ``start``; only every ``interval``-th one fires.
* A day of the month that a month lacks (31 in April) is skipped there, as in
  RRULE; ``-1`` is the last day.
* ``count`` is turned into ``until`` (the date of the N-th fire from
  ``start``) when the rule is normalized for saving (R27); runs skipped by
  coalescing count too.

Times are wall-clock times in the trigger's zone; DST is handled as in
:mod:`cron` (a skipped wall time fires an hour later, a repeated one once).
No dependency.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator, Optional
from zoneinfo import ZoneInfo

from app.core.pipelines import cron

FREQS = ("hourly", "daily", "weekly", "monthly")
WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")  # index = date.weekday()
_MAX_INTERVAL = {"hourly": 23, "daily": 366, "weekly": 52, "monthly": 12}
MAX_TIMES = 24
MAX_COUNT = 1000
_HORIZON_DAYS = 366 * 8
_KEYS = {"freq", "interval", "times", "minute", "window", "weekdays", "monthly",
         "start", "until", "count"}


class RuleError(cron.CronError):
    """The rule is not valid (a :class:`cron.CronError`, so callers catch both)."""


@dataclass(frozen=True)
class Rule:
    freq: str
    interval: int
    times: tuple[tuple[int, int], ...]   # (hour, minute), sorted
    weekdays: frozenset[int]             # date.weekday(); empty = any
    month_days: frozenset[int]           # 1..31, -1
    nth: Optional[tuple[int, int]]       # (n, weekday)
    last_workday: bool
    start: date
    until: Optional[date]
    window: Optional[tuple[int, int]]    # minutes of the day, inclusive (hourly)
    minute: int                          # hourly

    # -- days -------------------------------------------------------------

    def _in_step(self, d: date) -> bool:
        if self.interval == 1 or self.freq == "hourly":
            return True
        if self.freq == "daily":
            return (d - self.start).days % self.interval == 0
        if self.freq == "weekly":
            a = self.start - timedelta(days=self.start.weekday())
            b = d - timedelta(days=d.weekday())
            return ((b - a).days // 7) % self.interval == 0
        months = (d.year - self.start.year) * 12 + d.month - self.start.month
        return months % self.interval == 0

    def _monthly_day(self, d: date) -> bool:
        last = calendar.monthrange(d.year, d.month)[1]
        if self.last_workday:
            day = last
            while date(d.year, d.month, day).weekday() >= 5:
                day -= 1
            return d.day == day
        if self.nth is not None:
            n, wd = self.nth
            if d.weekday() != wd:
                return False
            if n == -1:
                return d.day + 7 > last
            return (d.day - 1) // 7 + 1 == n
        return d.day in self.month_days or (-1 in self.month_days and d.day == last)

    def day_matches(self, d: date) -> bool:
        if d < self.start or (self.until is not None and d > self.until):
            return False
        if self.weekdays and self.freq != "monthly" and d.weekday() not in self.weekdays:
            return False
        if self.freq == "monthly" and not self._monthly_day(d):
            return False
        return self._in_step(d)

    def times_of_day(self) -> tuple[tuple[int, int], ...]:
        if self.freq != "hourly":
            return self.times
        base = (self.window[0] // 60) if self.window else 0
        out = []
        for h in range(24):
            if (h - base) % self.interval:
                continue
            at = h * 60 + self.minute
            if self.window and not (self.window[0] <= at <= self.window[1]):
                continue
            out.append((h, self.minute))
        return tuple(out)


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------


def _time(text: Any, field: str) -> tuple[int, int]:
    parts = str(text).strip().split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise RuleError(f"{field}: '{text}' is not a time HH:MM")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise RuleError(f"{field}: '{text}' is not a time HH:MM")
    return h, m


def _date(text: Any, field: str) -> date:
    try:
        return date.fromisoformat(str(text).strip())
    except ValueError:
        raise RuleError(f"{field}: '{text}' is not a date YYYY-MM-DD")


def _int(value: Any, field: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            value = int(value.strip())
        else:
            raise RuleError(f"{field}: a whole number is required")
    if not low <= value <= high:
        raise RuleError(f"{field}: {value} is out of range {low}-{high}")
    return value


def _weekday(text: Any, field: str) -> int:
    t = str(text).strip().upper()[:2]
    if t not in WEEKDAYS:
        raise RuleError(f"{field}: '{text}' is not a weekday (MO … SU)")
    return WEEKDAYS.index(t)


def parse(raw: Any) -> Rule:
    """A :class:`Rule` from its JSON; ``start`` is required here (see :func:`normalize`)."""
    if not isinstance(raw, dict):
        raise RuleError("the rule must be an object")
    unknown = set(raw) - _KEYS
    if unknown:
        raise RuleError(f"unknown field(s): {', '.join(sorted(unknown))}")
    freq = raw.get("freq")
    if freq not in FREQS:
        raise RuleError(f"freq: one of {', '.join(FREQS)}")
    interval = _int(raw.get("interval", 1), "interval", 1, _MAX_INTERVAL[freq])

    times: tuple[tuple[int, int], ...] = ()
    minute = 0
    window = None
    if freq == "hourly":
        if raw.get("times"):
            raise RuleError("times: an hourly rule has 'minute' (and maybe 'window') instead")
        minute = _int(raw.get("minute", 0), "minute", 0, 59)
        if raw.get("window") is not None:
            w = raw["window"]
            if not isinstance(w, dict) or "from" not in w or "to" not in w:
                raise RuleError("window: {from: 'HH:MM', to: 'HH:MM'}")
            a, b = _time(w["from"], "window.from"), _time(w["to"], "window.to")
            window = (a[0] * 60 + a[1], b[0] * 60 + b[1])
            if window[0] > window[1]:
                raise RuleError("window: 'from' is after 'to'")
    else:
        if raw.get("window") is not None:
            raise RuleError("window: only an hourly rule has it")
        items = raw.get("times")
        if not isinstance(items, list) or not items:
            raise RuleError("times: at least one time HH:MM is required")
        if len(items) > MAX_TIMES:
            raise RuleError(f"times: at most {MAX_TIMES}")
        times = tuple(sorted({_time(t, "times") for t in items}))

    weekdays: set[int] = set()
    if raw.get("weekdays"):
        if freq == "monthly":
            raise RuleError("weekdays: a monthly rule picks its day in 'monthly'")
        if not isinstance(raw["weekdays"], list):
            raise RuleError("weekdays: a list such as ['MO', 'WE']")
        weekdays = {_weekday(w, "weekdays") for w in raw["weekdays"]}
    elif freq == "weekly":
        raise RuleError("weekdays: a weekly rule needs at least one weekday")

    month_days: set[int] = set()
    nth = None
    last_workday = False
    m = raw.get("monthly")
    if freq == "monthly":
        if not isinstance(m, dict):
            raise RuleError("monthly: {days: [...]}, {nth: N, weekday: 'FR'} or {last_workday: true}")
        kinds = [k for k in ("days", "nth", "last_workday") if m.get(k) not in (None, False, [])]
        if len(kinds) != 1:
            raise RuleError("monthly: exactly one of days, nth (+ weekday) or last_workday")
        if kinds[0] == "days":
            if not isinstance(m["days"], list):
                raise RuleError("monthly.days: a list of days 1-31 or -1 (the last)")
            for d in m["days"]:
                v = _int(d, "monthly.days", -1, 31)
                if v == 0:
                    raise RuleError("monthly.days: 1-31 or -1 (the last)")
                month_days.add(v)
        elif kinds[0] == "nth":
            n = _int(m["nth"], "monthly.nth", -1, 4)
            if n == 0:
                raise RuleError("monthly.nth: 1-4 or -1 (the last)")
            nth = (n, _weekday(m.get("weekday"), "monthly.weekday"))
        else:
            last_workday = True
    elif m is not None:
        raise RuleError("monthly: only a monthly rule has it")

    if raw.get("start") in (None, ""):
        raise RuleError("start: a start date is required")
    start = _date(raw["start"], "start")
    until = _date(raw["until"], "until") if raw.get("until") not in (None, "") else None
    if until is not None and until < start:
        raise RuleError("until: the end date is before the start date")

    rule = Rule(
        freq=freq, interval=interval, times=times, weekdays=frozenset(weekdays),
        month_days=frozenset(month_days), nth=nth, last_workday=last_workday,
        start=start, until=until, window=window, minute=minute,
    )
    if not rule.times_of_day():
        raise RuleError("window: no hour of the step falls inside the window")
    return rule


def normalize(raw: Any, tz: ZoneInfo, now: datetime) -> dict:
    """The rule as it is saved: defaults filled, ``start`` set (today in *tz*
    when missing, R28), ``count`` turned into ``until`` (R27)."""
    if not isinstance(raw, dict):
        raise RuleError("the rule must be an object")
    data = {k: v for k, v in raw.items() if v not in (None, "", [])}
    if "start" not in data:
        data["start"] = now.astimezone(tz).date().isoformat()
    count = data.pop("count", None)
    if count is not None:
        count = _int(count, "count", 1, MAX_COUNT)
        # A saved rule carries both (``until`` computed from ``count``):
        # the count wins and the date is computed again.
        data.pop("until", None)
    rule = parse(data)
    out: dict[str, Any] = {"freq": rule.freq, "interval": rule.interval}
    if rule.freq == "hourly":
        out["minute"] = rule.minute
        if rule.window:
            out["window"] = {"from": _hm(rule.window[0]), "to": _hm(rule.window[1])}
    else:
        out["times"] = [f"{h:02d}:{m:02d}" for h, m in rule.times]
    if rule.weekdays:
        out["weekdays"] = [WEEKDAYS[i] for i in sorted(rule.weekdays)]
    if rule.freq == "monthly":
        if rule.last_workday:
            out["monthly"] = {"last_workday": True}
        elif rule.nth:
            out["monthly"] = {"nth": rule.nth[0], "weekday": WEEKDAYS[rule.nth[1]]}
        else:
            out["monthly"] = {"days": sorted(rule.month_days, key=lambda d: (d < 0, d))}
    out["start"] = rule.start.isoformat()
    if count is not None:
        before = datetime.combine(rule.start, datetime.min.time(), tzinfo=tz) - timedelta(seconds=1)
        fires = upcoming(rule, before, tz, count)
        if not fires:
            raise RuleError("this schedule never fires")
        out["until"] = fires[-1].astimezone(tz).date().isoformat()
        out["count"] = count
    elif rule.until:
        out["until"] = rule.until.isoformat()
    return out


def _hm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


# ---------------------------------------------------------------------------
# fires
# ---------------------------------------------------------------------------


def next_after(rule: Rule, after: datetime, tz: ZoneInfo) -> Optional[datetime]:
    """The first fire strictly after *after* (aware), as UTC; None if never."""
    if after.tzinfo is None:
        after = after.replace(tzinfo=timezone.utc)
    after = after.astimezone(timezone.utc)
    hm = rule.times_of_day()
    day = max(after.astimezone(tz).date() - timedelta(days=1), rule.start)
    for _ in range(_HORIZON_DAYS):
        if rule.until is not None and day > rule.until:
            return None
        if rule.day_matches(day):
            best: Optional[datetime] = None
            for h, m in hm:
                at = cron._instant(day, h, m, tz)
                if at > after and (best is None or at < best):
                    best = at
            if best is not None:
                return best
        day += timedelta(days=1)
    return None


def upcoming(rule: Rule, after: datetime, tz: ZoneInfo, count: int) -> list[datetime]:
    out: list[datetime] = []
    at = after
    for _ in range(count):
        nxt = next_after(rule, at, tz)
        if nxt is None:
            break
        out.append(nxt)
        at = nxt
    return out


def iter_fires(rule: Rule, after: datetime, tz: ZoneInfo) -> Iterator[datetime]:
    at = after
    while True:
        nxt = next_after(rule, at, tz)
        if nxt is None:
            return
        yield nxt
        at = nxt


def check(raw: Any, tz_name: Optional[str], now: datetime) -> tuple[dict, Rule, ZoneInfo]:
    """Normalize and vet a rule for saving; raise :class:`RuleError`.

    A rule that has ended is not an error here only when it fired before;
    a rule that will never fire again is (as for cron).
    """
    tz = cron.zone(tz_name)
    data = normalize(raw, tz, now)
    rule = parse(data)
    fires = upcoming(rule, now, tz, 12)
    if not fires:
        raise RuleError("this schedule never fires (the end date has passed)")
    for a, b in zip(fires, fires[1:]):
        if b - a < cron.MIN_INTERVAL:
            raise RuleError(
                f"runs must be at least {int(cron.MIN_INTERVAL.total_seconds() // 60)} minutes apart"
            )
    return data, rule, tz


# ---------------------------------------------------------------------------
# text
# ---------------------------------------------------------------------------


def describe(data: dict) -> str:
    """A short English line for ChatMaster and logs (the UI builds its own, localized)."""
    freq = data.get("freq")
    n = int(data.get("interval") or 1)
    unit = {"hourly": "hour", "daily": "day", "weekly": "week", "monthly": "month"}.get(freq, "?")
    parts = [f"every {unit}" if n == 1 else f"every {n} {unit}s"]
    if data.get("weekdays"):
        parts.append("on " + ",".join(data["weekdays"]))
    m = data.get("monthly") or {}
    if m.get("days"):
        parts.append("on day(s) " + ",".join("last" if d == -1 else str(d) for d in m["days"]))
    elif m.get("nth"):
        parts.append(f"on the {'last' if m['nth'] == -1 else '#' + str(m['nth'])} {m.get('weekday')}")
    elif m.get("last_workday"):
        parts.append("on the last working day")
    if freq == "hourly":
        parts.append(f"at minute {int(data.get('minute') or 0):02d}")
        w = data.get("window")
        if w:
            parts.append(f"between {w.get('from')} and {w.get('to')}")
    else:
        parts.append("at " + ",".join(data.get("times") or []))
    if data.get("start"):
        parts.append(f"from {data['start']}")
    if data.get("count"):
        parts.append(f"{data['count']} runs (until {data.get('until')})")
    elif data.get("until"):
        parts.append(f"until {data['until']}")
    return " ".join(parts)


def to_rrule(data: dict) -> Optional[str]:
    """The rule as an RRULE string, for show and export only; None when RRULE
    cannot say it exactly (times whose hours × minutes are not a grid)."""
    try:
        rule = parse(data)
    except RuleError:
        return None
    parts = [f"FREQ={rule.freq.upper()}"]
    if rule.interval > 1 and rule.freq != "hourly":
        parts.append(f"INTERVAL={rule.interval}")
    hm = rule.times_of_day()
    hours = sorted({h for h, _ in hm})
    minutes = sorted({m for _, m in hm})
    if len(hours) * len(minutes) != len(hm):
        return None
    if rule.freq == "hourly":
        parts[0] = "FREQ=DAILY"
    if rule.weekdays:
        parts.append("BYDAY=" + ",".join(WEEKDAYS[i] for i in sorted(rule.weekdays)))
    if rule.freq == "monthly":
        if rule.last_workday:
            parts.append("BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1")
        elif rule.nth:
            parts.append(f"BYDAY={rule.nth[0]}{WEEKDAYS[rule.nth[1]]}")
        else:
            parts.append("BYMONTHDAY=" + ",".join(str(d) for d in sorted(rule.month_days)))
    parts.append("BYHOUR=" + ",".join(str(h) for h in hours))
    parts.append("BYMINUTE=" + ",".join(str(m) for m in minutes))
    if rule.until:
        parts.append(f"UNTIL={rule.until.strftime('%Y%m%d')}T235959")
    return ";".join(parts)


__all__ = [
    "Rule", "RuleError", "FREQS", "WEEKDAYS", "parse", "normalize", "check",
    "next_after", "upcoming", "iter_fires", "describe", "to_rrule",
]
