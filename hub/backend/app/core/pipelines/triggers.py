"""Scheduled pipeline runs (internal design notes E8, R17, R18, R20).

A ``pipeline_trigger`` of type ``cron`` holds a five-field schedule
(``config["cron"]``) or a calendar rule (``config["rule"]``, E10 —
:mod:`rule`), the IANA zone it is read in (the saving user's Hub setting, R17), the input of its
runs and ``next_fire_at`` in UTC.

:func:`fire_due_triggers` runs from the watchdog every few seconds. It takes
one due trigger at a time with ``FOR UPDATE SKIP LOCKED`` and moves its
``next_fire_at`` in the same transaction that queues the run, so two workers
never fire the same slot; the run's ``idempotency_key`` (``cron:<trigger>:
<scheduled time>``) is the second guard.

* **Missed fires** (the Hub was down): at most one per trigger — the latest
  missed slot — queued at its scheduled time; the next fire is computed from
  now (R20).
* **Coalescing**: while a run of the trigger is still queued (the room is
  busy, R18) a new slot queues nothing — a schedule cannot pile up a queue of
  paid work. The skip is recorded on the trigger.
* A run that cannot start (role not bound, input no longer fits the
  template) is recorded in ``last_error``; the room's chat hears about it
  once per distinct error.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pipelines import cron
from app.core.pipelines import rule as prule
from app.core.pipelines import runs as engine
from app.models.pipeline import (
    RUN_QUEUED,
    TRIGGER_CRON,
    PipelineDef,
    PipelineRun,
    PipelineTrigger,
)

logger = logging.getLogger(__name__)

PIPELINE_TRIGGER_FAILED = "PIPELINE_TRIGGER_FAILED"

MAX_TRIGGERS_PER_PIPELINE = 10
PREVIEW_FIRES = 5
# Triggers fired per watchdog pass; the rest wait for the next pass (5 s).
_BATCH = 20
# Bound on walking missed slots after a long downtime.
_MAX_MISSED_WALK = 20000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def idempotency_key(trigger_id: UUID, scheduled: datetime) -> str:
    return f"cron:{trigger_id}:{_iso(scheduled)}"


def _calc(schedule: Any):
    """The module that computes fires of *schedule* (cron or rule)."""
    return prule if isinstance(schedule, prule.Rule) else cron


def schedule_of(trigger: PipelineTrigger) -> tuple[Any, Any]:
    config = trigger.config or {}
    tz = cron.zone(config.get("timezone"))
    if config.get("rule"):
        return prule.parse(config["rule"]), tz
    return cron.parse(config.get("cron") or ""), tz


def next_after(schedule: Any, after: datetime, tz: Any) -> Optional[datetime]:
    return _calc(schedule).next_after(schedule, after, tz)


def upcoming(schedule: Any, after: datetime, tz: Any, count: int) -> list[datetime]:
    return _calc(schedule).upcoming(schedule, after, tz, count)


def compute_next(trigger: PipelineTrigger, after: datetime) -> Optional[datetime]:
    schedule, tz = schedule_of(trigger)
    return next_after(schedule, after, tz)


def check_schedule(expression: Optional[str], rule_raw: Any, tz_name: Optional[str],
                   now: datetime) -> tuple[dict, Any, Any]:
    """Vet a schedule for saving: exactly one of *expression* (cron) and
    *rule_raw*. Returns ``(config part to store, schedule, zone)``; raises
    :class:`cron.CronError` (a rule error is one too)."""
    has_cron = bool(expression and str(expression).strip())
    has_rule = rule_raw not in (None, {}, "")
    if has_cron and has_rule:
        raise cron.CronError("give a cron expression or a rule, not both")
    if has_rule:
        data, schedule, tz = prule.check(rule_raw, tz_name, now)
        return {"rule": data}, schedule, tz
    if not has_cron:
        raise cron.CronError("a schedule is required")
    schedule, tz = cron.check(expression, tz_name, now)
    return {"cron": " ".join(str(expression).split())}, schedule, tz


def schedule_text(config: dict) -> str:
    """One line for ChatMaster: the cron expression or the rule in words."""
    if config.get("rule"):
        return f"rule '{prule.describe(config['rule'])}'"
    return f"cron '{config.get('cron')}'"


def preview(expression: Optional[str], tz_name: Optional[str], now: Optional[datetime] = None,
            count: int = PREVIEW_FIRES, *, rule_raw: Any = None) -> tuple[dict, list[datetime]]:
    """``(stored schedule part, next *count* fires)``; raises :class:`cron.CronError`."""
    now = now or _now()
    part, schedule, tz = check_schedule(expression, rule_raw, tz_name, now)
    return part, upcoming(schedule, now, tz, count)


def trigger_out(trigger: PipelineTrigger, now: Optional[datetime] = None) -> dict:
    config = trigger.config or {}
    nxt: list[str] = []
    if trigger.enabled and trigger.next_fire_at is not None:
        try:
            schedule, tz = schedule_of(trigger)
            first = trigger.next_fire_at
            nxt = [_iso(first)] + [
                _iso(t) for t in upcoming(schedule, first, tz, PREVIEW_FIRES - 1)
            ]
        except cron.CronError:
            nxt = []
    return {
        "id": str(trigger.id),
        "pipeline_id": str(trigger.def_id),
        "type": trigger.type,
        "cron": config.get("cron"),
        "rule": config.get("rule"),
        "rrule": prule.to_rrule(config["rule"]) if config.get("rule") else None,
        "timezone": config.get("timezone") or "UTC",
        "input": config.get("input"),
        "enabled": trigger.enabled,
        "next_fire_at": trigger.next_fire_at,
        "next_fires": nxt,
        "last_fired_at": trigger.last_fired_at,
        "last_run_id": str(trigger.last_run_id) if trigger.last_run_id else None,
        "last_error": trigger.last_error,
        "last_skip": config.get("last_skip"),
        "created_by": str(trigger.created_by) if trigger.created_by else None,
        "created_at": trigger.created_at,
        "updated_at": trigger.updated_at,
    }


def _latest_missed(trigger: PipelineTrigger, now: datetime) -> tuple[datetime, int, Optional[datetime]]:
    """``(slot to fire, earlier due slots dropped, next fire after now)``.

    The slot to fire is the latest due one; earlier missed slots are dropped
    (R20).
    """
    schedule, tz = schedule_of(trigger)
    slot = trigger.next_fire_at
    dropped = 0
    nxt: Optional[datetime] = None
    for i, at in enumerate(_calc(schedule).iter_fires(schedule, slot, tz)):
        if at > now:
            nxt = at
            break
        if i >= _MAX_MISSED_WALK:
            # Down for months: fire the slot as of now rather than walk on.
            nxt = next_after(schedule, now, tz)
            dropped += 1
            slot = now
            break
        slot = at
        dropped += 1
    return slot, dropped, nxt


async def _queued_run_of(trigger: PipelineTrigger, db: AsyncSession) -> Optional[PipelineRun]:
    return (
        await db.execute(
            select(PipelineRun).where(
                PipelineRun.def_id == trigger.def_id,
                PipelineRun.status == RUN_QUEUED,
                PipelineRun.idempotency_key.like(f"cron:{trigger.id}:%"),
            ).limit(1)
        )
    ).scalars().first()


async def _report_failure(trigger: PipelineTrigger, pdef: PipelineDef, error: str,
                          db: AsyncSession, *, content: Optional[str] = None) -> None:
    """One chat line about a trigger whose run did not start.

    *content* replaces the default text — a webhook's error may quote its
    payload, which is untrusted and must not reach the chat (E9).
    """
    from app.core.events import emit_event

    try:
        await emit_event(
            room_id=pdef.room_id,
            event_type=PIPELINE_TRIGGER_FAILED,
            content=content or f'Scheduled run of pipeline "{pdef.name}" did not start: {error}',
            db=db,
            metadata={"pipeline_id": str(pdef.id), "pipeline_name": pdef.name,
                      "trigger_id": str(trigger.id), "error": error},
        )
    except Exception:
        logger.exception("pipelines: could not report trigger %s failure", trigger.id)
        await db.rollback()


async def _fire_one(db: AsyncSession, now: datetime) -> bool:
    """Fire the earliest due trigger; False when none is due."""
    row = (
        await db.execute(
            select(PipelineTrigger, PipelineDef)
            .join(PipelineDef, PipelineDef.id == PipelineTrigger.def_id)
            .where(
                PipelineTrigger.type == TRIGGER_CRON,
                PipelineTrigger.enabled.is_(True),
                PipelineTrigger.next_fire_at.is_not(None),
                PipelineTrigger.next_fire_at <= now,
                PipelineDef.archived_at.is_(None),
            )
            .order_by(PipelineTrigger.next_fire_at, PipelineTrigger.id)
            .limit(1)
            .with_for_update(of=PipelineTrigger, skip_locked=True)
        )
    ).first()
    if row is None:
        await db.commit()
        return False
    trigger, pdef = row
    config = dict(trigger.config or {})

    try:
        slot, dropped, nxt = _latest_missed(trigger, now)
    except cron.CronError as exc:
        # Cannot happen for a saved trigger; do not spin on it.
        trigger.enabled = False
        trigger.next_fire_at = None
        trigger.last_error = f"invalid schedule: {exc}"
        db.add(trigger)
        await db.commit()
        return True

    trigger.next_fire_at = nxt
    trigger.last_fired_at = now
    trigger.updated_at = now
    payload = {"trigger_id": str(trigger.id), "scheduled_at": _iso(slot)}
    if dropped:
        payload["missed"] = dropped

    if await _queued_run_of(trigger, db) is not None:
        config["last_skip"] = {"scheduled_at": _iso(slot), "reason": "previous_run_queued"}
        trigger.config = config
        db.add(trigger)
        await db.commit()
        logger.info("pipelines: trigger %s slot %s skipped, a run is still queued", trigger.id, slot)
        return True

    config.pop("last_skip", None)
    trigger.config = config
    db.add(trigger)
    previous_error = trigger.last_error
    trigger_id = trigger.id
    try:
        # create_run commits the trigger's new next_fire_at together with
        # the run, and only then releases the row lock.
        run, _created = await engine.create_run(
            pdef, db,
            run_input=config.get("input") or {},
            trigger_type=TRIGGER_CRON,
            created_by=trigger.created_by,
            idempotency_key=idempotency_key(trigger.id, slot),
            trigger_payload=payload,
            queued_at=slot,
        )
    except engine.RunInputError as exc:
        error = "; ".join(exc.errors)
        trigger.last_error = error
        db.add(trigger)
        await db.commit()
        logger.info("pipelines: trigger %s did not start a run: %s", trigger.id, error)
        if error != previous_error:
            await _report_failure(trigger, pdef, error, db)
        return True
    except Exception:
        logger.exception("pipelines: trigger %s could not queue a run", trigger_id)
        await db.rollback()
        # Move the trigger on anyway, or the same slot fails every pass.
        fresh = await db.get(PipelineTrigger, trigger_id)
        if fresh is not None and fresh.next_fire_at is not None and fresh.next_fire_at <= now:
            fresh.next_fire_at = nxt
            fresh.last_fired_at = now
            fresh.last_error = "the run could not be queued (internal error)"
            db.add(fresh)
            await db.commit()
        return True

    trigger = await db.get(PipelineTrigger, trigger.id)
    if trigger is not None:
        trigger.last_run_id = run.id
        trigger.last_error = None
        db.add(trigger)
        await db.commit()
    logger.info("pipelines: trigger %s queued run %s for %s", trigger and trigger.id, run.id, slot)
    return True


async def fire_due_triggers(db: AsyncSession, now: Optional[datetime] = None) -> int:
    """Fire every due cron trigger (up to a batch); return how many were handled."""
    fired = 0
    for _ in range(_BATCH):
        current = now or _now()
        try:
            if not await _fire_one(db, current):
                break
        except Exception:
            logger.exception("pipelines: firing a trigger failed")
            await db.rollback()
            break
        fired += 1
    return fired
