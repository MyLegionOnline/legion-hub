"""ChatMaster trigger proposals (internal design notes E8/E9 follow-up).

A schedule, a webhook or a chain trigger spends money without a person (R10), and a webhook's
key must reach the person, not the chat. So ChatMaster never creates or
changes a trigger itself: ``pipeline_trigger_propose`` checks it with the same
rules as the Triggers tab and posts a ``PIPELINE_TRIGGER_PROPOSED`` card. The
person presses "Create" / "Apply"
(``POST /rooms/{id}/pipelines/trigger-proposals/{message_id}/save``); a new
webhook's key is shown once on the card, from that response only.

Card metadata: ``action`` (``create`` | ``update``), ``pipeline_id``,
``pipeline_name``, ``type``, ``trigger_id`` (update), ``changes`` — the
fields to send as they would go to the triggers API — ``timezone``,
``next_fires`` and ``cron`` or ``rule`` + ``rule_text`` (E10) for a schedule,
``webhook`` (its config) for a webhook, ``chain`` (its config plus
``source_pipeline_name``) for a ``pipeline_finished`` trigger
(internal design notes E3), ``note``,
``status`` (``pending`` → ``saved`` / ``dismissed``).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pipelines import chain as pchain
from app.core.pipelines import cron
from app.core.pipelines import rule as prule
from app.core.pipelines import webhooks as pwebhooks
from app.core.pipelines.proposals import PROPOSAL_PENDING, ProposalResult, find_pipeline
from app.models.pipeline import (
    TRIGGER_CRON,
    TRIGGER_PIPELINE_FINISHED,
    TRIGGER_WEBHOOK,
    PipelineDef,
    PipelineTrigger,
    PipelineVersion,
)

logger = logging.getLogger(__name__)

PIPELINE_TRIGGER_PROPOSED = "PIPELINE_TRIGGER_PROPOSED"
ACTION_CREATE = "create"
ACTION_UPDATE = "update"
NOTE_MAX = 500
# What only a chain trigger has; the source may be named by id or by name.
_CHAIN_ONLY = ("source_pipeline", "source_pipeline_id", "statuses")


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


async def user_timezone(db: AsyncSession, user_id: Optional[UUID], room_id: UUID) -> str:
    """The proposing person's zone (R17); the room's creator when unknown."""
    from app.models.room import Room
    from app.models.user import User

    if user_id is None:
        room = await db.get(Room, room_id)
        user_id = getattr(room, "creator_id", None)
    user = await db.get(User, user_id) if user_id else None
    return getattr(user, "timezone", None) or "UTC"


async def _spec(pdef: PipelineDef, db: AsyncSession) -> dict:
    version = (
        await db.execute(
            select(PipelineVersion).where(
                PipelineVersion.def_id == pdef.id, PipelineVersion.version == pdef.current_version,
            )
        )
    ).scalars().first()
    return version.spec if version is not None else {}


async def propose_trigger(
    *,
    room_id: UUID,
    session_id: Optional[UUID],
    user_id: Optional[UUID],
    args: dict[str, Any],
    db: AsyncSession,
) -> ProposalResult:
    """Validate a ChatMaster trigger proposal and post its card; nothing is saved."""
    from app.core.events import emit_event
    from app.core.pipelines.runs import input_errors

    out = ProposalResult()
    pdef = await find_pipeline(room_id, args.get("pipeline"), db)
    if pdef is None:
        out.errors.append("pipeline: pass the id or exact name of a pipeline in this room (see pipeline_list)")
        return out

    trig: Optional[PipelineTrigger] = None
    ref = str(args.get("trigger_id") or "").strip()
    if ref:
        try:
            trig = await db.get(PipelineTrigger, UUID(ref))
        except ValueError:
            trig = None
        if trig is None or trig.def_id != pdef.id:
            out.errors.append(f"trigger_id: no trigger {ref!r} on this pipeline (see pipeline_triggers)")
            return out
    action = ACTION_UPDATE if trig else ACTION_CREATE
    kind = trig.type if trig else str(args.get("type") or TRIGGER_CRON)
    if kind not in (TRIGGER_CRON, TRIGGER_WEBHOOK, TRIGGER_PIPELINE_FINISHED):
        out.errors.append("type: 'cron' (a schedule), 'webhook' or 'pipeline_finished' (after another pipeline)")
        return out
    if kind != TRIGGER_PIPELINE_FINISHED:
        for key in _CHAIN_ONLY:
            if args.get(key) not in (None, "", []):
                out.errors.append(f"{key}: only a pipeline_finished trigger has it")
        if out.errors:
            return out
    if trig is None:
        count = (
            await db.execute(
                select(func.count()).select_from(PipelineTrigger).where(PipelineTrigger.def_id == pdef.id)
            )
        ).scalar_one()
        from app.core.pipelines.triggers import MAX_TRIGGERS_PER_PIPELINE

        if count >= MAX_TRIGGERS_PER_PIPELINE:
            out.errors.append(f"this pipeline already has {MAX_TRIGGERS_PER_PIPELINE} triggers, the most it can have")
            return out

    spec = await _spec(pdef, db)
    changes: dict[str, Any] = {}
    if "enabled" in args and args["enabled"] is not None:
        if not isinstance(args["enabled"], bool):
            out.errors.append("enabled: true or false")
            return out
        changes["enabled"] = args["enabled"]
    if "input" in args and args["input"] is not None:
        changes["input"] = args["input"]
    metadata: dict[str, Any] = {}

    if kind == TRIGGER_CRON:
        for key in pwebhooks.normalize_config({}).keys() - {"input"}:
            if args.get(key) not in (None, "", [], {}):
                out.errors.append(f"{key}: only a webhook has it")
        if out.errors:
            return out
        expr = args.get("cron")
        rule_raw = args.get("rule")
        if isinstance(rule_raw, str):
            import json

            try:
                rule_raw = json.loads(rule_raw) if rule_raw.strip() else None
            except ValueError as exc:
                out.errors.append(f"rule: not valid JSON ({exc})")
                return out
        if expr not in (None, "") and rule_raw not in (None, {}):
            out.errors.append("give 'cron' or 'rule', not both")
            return out
        new_schedule = expr not in (None, "") or rule_raw not in (None, {})
        if not new_schedule and trig is None:
            out.errors.append("cron: a schedule is required, e.g. '0 9 * * 1-5' (or a calendar rule in 'rule')")
            return out
        tz_name = await user_timezone(db, user_id, room_id)
        current = (trig.config or {}) if trig else {}
        # A schedule the person saves is read in their zone (R17); an
        # unchanged schedule keeps the zone it was saved in.
        zone = tz_name if new_schedule else (current.get("timezone") or "UTC")
        now = datetime.now(timezone.utc)
        from app.core.pipelines.triggers import check_schedule

        try:
            if new_schedule:
                part, schedule, tz = check_schedule(expr, rule_raw, zone, now)
                changes.update(part)
            else:
                # Unchanged schedule (only input / on-off): no re-vetting, an
                # ended rule may still be turned off.
                part = {k: current[k] for k in ("cron", "rule") if current.get(k)}
                tz = cron.zone(zone)
                schedule = (prule.parse(part["rule"]) if part.get("rule")
                            else cron.parse(part.get("cron") or ""))
        except cron.CronError as exc:
            field = "rule" if isinstance(exc, prule.RuleError) else "cron"
            out.errors.append(f"{field}: {exc}")
            return out
        run_input = changes.get("input", current.get("input") if trig else {})
        errors = input_errors(spec, {} if run_input is None else run_input)
        if errors:
            out.errors.extend(errors)
            return out
        from app.core.pipelines.triggers import upcoming

        metadata["timezone"] = zone
        metadata["cron"] = part.get("cron")
        if part.get("rule"):
            metadata["rule"] = part["rule"]
            metadata["rule_text"] = prule.describe(part["rule"])
        metadata["next_fires"] = [_iso(t) for t in upcoming(schedule, now, tz, 5)]
    elif kind == TRIGGER_PIPELINE_FINISHED:
        if not await _chain_changes(pdef, trig, args, changes, metadata, spec, out, db):
            return out
    else:
        if args.get("cron") not in (None, "") or args.get("rule") not in (None, {}, ""):
            out.errors.append("cron/rule: a webhook has no schedule")
            return out
        given = {k: args[k] for k in ("auth", "filters", "input_map", "idempotency_path",
                                      "max_runs_per_hour") if args.get(k) is not None}
        base = pwebhooks.config_from(trig) if trig else {}
        merged = {**base, **given}
        if "input" in changes:
            merged["input"] = changes["input"]
        try:
            config = pwebhooks.normalize_config(merged)
        except pwebhooks.WebhookConfigError as exc:
            out.errors.extend(exc.errors)
            return out
        if not config["input_map"]:
            errors = input_errors(spec, config["input"])
            if errors:
                out.errors.extend(errors)
                out.errors.append("(without input_map every run gets this fixed input, so it must fit)")
                return out
        for key in given:
            changes[key] = config[key]
        if "input" in changes:
            changes["input"] = config["input"]
        metadata["webhook"] = {k: v for k, v in config.items()}

    if trig is not None and not changes:
        out.errors.append("nothing to change: pass the fields to change (cron or rule, source_pipeline, statuses, input, enabled, filters …)")
        return out

    note = " ".join(str(args.get("note") or "").split())[:NOTE_MAX]
    metadata.update({
        "session_id": str(session_id) if session_id else None,
        "status": PROPOSAL_PENDING,
        "action": action,
        "type": kind,
        "pipeline_id": str(pdef.id),
        "pipeline_name": pdef.name,
        "trigger_id": str(trig.id) if trig else None,
        "changes": changes,
        "note": note,
    })
    what = WHAT.get(kind, kind)
    verb = "change" if trig else "new"
    msg = await emit_event(
        room_id=room_id,
        event_type=PIPELINE_TRIGGER_PROPOSED,
        content=f"[Trigger proposed ({verb} {what}) for pipeline: {pdef.name}]",
        db=db,
        metadata=metadata,
    )
    out.message_id = msg.id
    out.metadata = metadata
    logger.info("pipelines: trigger proposal %s posted in room %s (%s %s)", msg.id, room_id, verb, what)
    return out


async def _chain_changes(pdef: PipelineDef, trig: Optional[PipelineTrigger], args: dict[str, Any],
                         changes: dict[str, Any], metadata: dict[str, Any], spec: dict,
                         out: ProposalResult, db: AsyncSession) -> bool:
    """Check a ``pipeline_finished`` proposal as the API would (E2: a live
    source of the room, not the pipeline itself, no loop, a fitting static
    input) and fill *changes* and ``metadata["chain"]``; False on errors."""
    from app.core.pipelines.runs import input_errors

    for key in ("cron", "rule", "auth", "idempotency_path"):
        if args.get(key) not in (None, "", {}):
            out.errors.append(f"{key}: a pipeline_finished trigger has no {key}")
    if out.errors:
        return False
    given = {k: args[k] for k in ("statuses", "filters", "input_map", "max_runs_per_hour")
             if args.get(k) is not None}
    ref = args.get("source_pipeline_id") or args.get("source_pipeline")
    base = pchain.config_from(trig) if trig else {}
    new_source = False
    source: Optional[PipelineDef] = None
    if ref not in (None, ""):
        source = await find_pipeline(pdef.room_id, str(ref), db)
        if source is None:
            out.errors.append("source_pipeline: pass the id or exact name of another pipeline in this room "
                              "(see pipeline_list)")
            return False
        if source.id == pdef.id:
            out.errors.append("source_pipeline: a pipeline cannot run after itself")
            return False
        new_source = str(source.id) != str(base.get("source_pipeline_id"))
        given["source_pipeline_id"] = str(source.id)
    elif trig is None:
        out.errors.append("source_pipeline: the pipeline (id or exact name) after which this one runs")
        return False
    merged = {**base, **given}
    if "input" in changes:
        merged["input"] = changes["input"]
    try:
        config = pchain.normalize_config(merged, def_id=pdef.id)
    except pchain.ChainConfigError as exc:
        out.errors.extend(exc.errors)
        return False
    source_id = UUID(config["source_pipeline_id"])
    if source is None:
        source = await db.get(PipelineDef, source_id)
    looped = await pchain.loop_error(db, pdef.room_id, source_id, pdef.id,
                                     exclude_trigger_id=trig.id if trig else None)
    if looped is not None:
        out.errors.append(looped[0])
        return False
    if not config["input_map"]:
        errors = input_errors(spec, config["input"])
        if errors:
            out.errors.extend(errors)
            out.errors.append("(without input_map every run gets this fixed input, so it must fit)")
            return False
    for key in given:
        if key != "source_pipeline_id" or new_source or trig is None:
            changes[key] = config[key]
    if "input" in changes:
        changes["input"] = config["input"]
    metadata["chain"] = {**config, "source_pipeline_name": source.name if source else None}
    return True


WHAT = {TRIGGER_CRON: "schedule", TRIGGER_WEBHOOK: "webhook", TRIGGER_PIPELINE_FINISHED: "chain trigger"}


__all__ = [
    "WHAT", "PIPELINE_TRIGGER_PROPOSED", "ACTION_CREATE", "ACTION_UPDATE", "propose_trigger", "user_timezone",
]
