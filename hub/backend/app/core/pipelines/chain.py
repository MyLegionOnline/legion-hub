"""Chain triggers: a pipeline starts when another one finishes
(internal design notes).

A ``pipeline_trigger`` of type ``pipeline_finished`` belongs to the pipeline
it starts (B) and names the one it listens to (A) in
``config["source_pipeline_id"]``; both are pipelines of the same room (R1).

``config``::

    {"source_pipeline_id": "<A>",
     "statuses": ["succeeded"],            # R2, which ends of A count
     "filters": [{path, op, value}],       # as webhook filters
     "input": {...}, "input_map": {"field": "<event path>"},
     "max_runs_per_hour": 20}              # R5

The **event** a finished run of A gives — what ``filters`` and
``input_map`` read::

    {"run": {<A's report without "nodes">, "nodes_by_key": {key: {"status", ...}}},
     "outputs": {key: <output>, <group key>: [{"item_index", "output"}, ...]}}

Outputs are the full outputs as A's prompts read them (R3): null for a node
that did not succeed or was not taken. An event over
:data:`MAX_EVENT_BYTES` queues nothing (:class:`EventTooLarge`).

Paths start with ``run`` or ``outputs`` (``outputs.check.ok``,
``run.nodes_by_key.repair.status``); a number indexes a list.

Loops (R4): a run started by a chain trigger carries ``depth`` in its
``trigger_payload``; the run it starts in turn gets ``depth + 1`` and none is
queued past :data:`MAX_DEPTH`.

Firing (E1, R6) is level-triggered from the watchdog:
:func:`fire_chain_triggers` walks each enabled chain trigger's source runs
that finished after ``cursor["after"]`` (the trigger's ``created_at`` until
the first one), one run per transaction with the trigger row locked
``FOR UPDATE SKIP LOCKED``, and moves the cursor past it whatever the
outcome. The run's ``idempotency_key`` is the second guard, so a restart
between A's end and B's queueing neither loses nor doubles B.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pipelines import webhooks as wh
from app.models.pipeline import (
    RUN_CANCELLED,
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_SKIPPED,
    RUN_SUCCEEDED,
    RUN_TERMINAL_STATUSES,
    TRIGGER_PIPELINE,
    TRIGGER_PIPELINE_FINISHED,
    PipelineDef,
    PipelineRun,
    PipelineTrigger,
)

logger = logging.getLogger(__name__)

# R2: the ends of a run a chain trigger may listen to. ``skipped`` (the run
# never started) is not an event.
CHAIN_STATUSES = (RUN_SUCCEEDED, RUN_PARTIAL, RUN_FAILED, RUN_CANCELLED)
DEFAULT_STATUSES = (RUN_SUCCEEDED,)
# R5
DEFAULT_MAX_RUNS_PER_HOUR = 20
# R4: A → B → C → D is the longest chain one run of A can start.
MAX_DEPTH = 3
# R3
MAX_EVENT_BYTES = 64 * 1024

ROOTS = ("run", "outputs")

# Results kept on the trigger for the UI (E1), next to the webhook ones.
RESULT_QUEUED = wh.RESULT_QUEUED
RESULT_DUPLICATE = wh.RESULT_DUPLICATE
RESULT_FILTERED = wh.RESULT_FILTERED
RESULT_STATUS = "status_not_listened"
RESULT_TOO_DEEP = "chain_too_deep"
RESULT_EVENT_TOO_LARGE = "event_too_large"
RESULT_RATE_LIMITED = wh.RESULT_RATE_LIMITED
RESULT_INVALID_INPUT = wh.RESULT_INVALID_INPUT


class ChainConfigError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


class EventTooLarge(ValueError):
    def __init__(self, size: int):
        super().__init__(f"the event of the finished run is {size} bytes, over {MAX_EVENT_BYTES}")
        self.size = size


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def _path_error(path: Any, where: str, whole: bool) -> Optional[str]:
    """A path into the event: ``run…`` or ``outputs…``."""
    if not isinstance(path, str) or not path.strip():
        return f"{where}: a path is required"
    path = path.strip()
    if len(path) > wh.MAX_PATH_LEN:
        return f"{where}: the path is longer than {wh.MAX_PATH_LEN} characters"
    segments = path.split(".")
    if len(segments) > wh.MAX_PATH_SEGMENTS or any(not s for s in segments):
        return f"{where}: '{path}' is not a path (fields joined by dots)"
    if segments[0] not in ROOTS:
        return f"{where}: a path starts with 'run' or 'outputs'"
    if len(segments) == 1 and not whole:
        return f"{where}: '{path}' is the whole {path}; name a field in it"
    return None


def _uuid(value: Any) -> Optional[UUID]:
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value.strip())
    except ValueError:
        return None


def normalize_config(raw: Mapping[str, Any], *, def_id: Optional[UUID] = None) -> dict:
    """The ``config`` of a chain trigger of pipeline *def_id*; raises :class:`ChainConfigError`.

    Whether the source is a pipeline of the same room, and whether the
    trigger closes a loop, needs the database: the API checks it (E2).
    """
    errors: list[str] = []
    source = _uuid(raw.get("source_pipeline_id"))
    if source is None:
        errors.append("source_pipeline_id: the id of the pipeline to run after")
    elif def_id is not None and source == def_id:
        errors.append("source_pipeline_id: a pipeline cannot run after itself")

    statuses_raw = raw.get("statuses")
    statuses: list[str] = list(DEFAULT_STATUSES)
    if statuses_raw is not None:
        if not isinstance(statuses_raw, list) or not statuses_raw:
            errors.append(f"statuses: a list of one or more of {', '.join(CHAIN_STATUSES)}")
        else:
            bad = [s for s in statuses_raw if s not in CHAIN_STATUSES]
            if bad:
                errors.append(f"statuses: one or more of {', '.join(CHAIN_STATUSES)}")
            else:
                # Keep a stable order: the UI and the agent print it.
                statuses = [s for s in CHAIN_STATUSES if s in statuses_raw]

    filters = wh.normalize_filters(raw.get("filters"), errors, _path_error)
    input_map = wh.normalize_input_map(raw.get("input_map"), errors, _path_error, source="event")
    limit = wh.normalize_max_runs(raw.get("max_runs_per_hour"), errors, DEFAULT_MAX_RUNS_PER_HOUR)
    static_input = wh.normalize_static_input(raw.get("input"), input_map, errors)

    if errors:
        raise ChainConfigError(errors)
    return {
        "source_pipeline_id": str(source),
        "statuses": statuses,
        "filters": filters,
        "input_map": input_map,
        "max_runs_per_hour": limit,
        "input": static_input,
    }


def config_from(trigger: PipelineTrigger) -> dict:
    config = trigger.config or {}
    return {
        "source_pipeline_id": config.get("source_pipeline_id"),
        "statuses": list(config.get("statuses") or DEFAULT_STATUSES),
        "filters": config.get("filters") or [],
        "input_map": config.get("input_map") or {},
        "max_runs_per_hour": config.get("max_runs_per_hour") or DEFAULT_MAX_RUNS_PER_HOUR,
        "input": config.get("input") if config.get("input") is not None else {},
    }


# ---------------------------------------------------------------------------
# event
# ---------------------------------------------------------------------------


def make_event(report: dict, spec: dict, state: dict, outputs: dict[str, Any]) -> dict:
    """The event of a finished run from its report, spec, state and node outputs.

    ``nodes_by_key`` has every top-level node (groups included): the status
    from the report's row, else from ``run.state`` (groups, skipped nodes),
    and ``decision`` of an approval.
    """
    rows = {
        r.get("key"): r for r in report.get("nodes") or []
        if r.get("group") is None and r.get("item") is None
    }
    nodes_state = (state or {}).get("nodes") or {}
    nodes_by_key: dict[str, dict] = {}
    for node in spec.get("nodes") or []:
        key = node.get("key")
        row = rows.get(key) or {}
        entry: dict[str, Any] = {
            "status": row.get("status") or (nodes_state.get(key) or {}).get("status") or "pending",
        }
        if row.get("decision") is not None:
            entry["decision"] = row["decision"]
        reason = row.get("reason") or (nodes_state.get(key) or {}).get("reason")
        if reason:
            entry["reason"] = reason
        nodes_by_key[key] = entry
    run = {k: v for k, v in report.items() if k != "nodes"}
    run["nodes_by_key"] = nodes_by_key
    return {"run": run, "outputs": outputs}


def check_event_size(event: dict) -> int:
    """The event's size in bytes; raises :class:`EventTooLarge` over the cap."""
    size = len(json.dumps(event, default=str, ensure_ascii=False).encode("utf-8"))
    if size > MAX_EVENT_BYTES:
        raise EventTooLarge(size)
    return size


async def build_event(run: PipelineRun, db: AsyncSession) -> dict:
    """The event of a finished run of the source pipeline (E1 calls it)."""
    from app.core.pipelines import report as preport
    from app.core.pipelines import runs as engine

    spec = await engine.run_spec(run, db)
    tasks = await engine.run_tasks(run.id, db)
    report = run.report or await preport.build_report(run, db, spec=spec, tasks=tasks)
    event = make_event(report, spec, run.state or {}, engine.node_outputs(run, spec, tasks))
    check_event_size(event)
    return event


# ---------------------------------------------------------------------------
# decisions
# ---------------------------------------------------------------------------


def skip_reason(config: dict, status: str, event: dict) -> Optional[tuple[str, Optional[str]]]:
    """``(result, detail)`` when a finished run with *status* queues nothing, else None."""
    if status not in (config.get("statuses") or DEFAULT_STATUSES):
        return RESULT_STATUS, status
    failed = wh.failed_filter(config.get("filters") or [], event, {})
    if failed is not None:
        return RESULT_FILTERED, failed
    return None


def build_input(config: dict, event: dict) -> Any:
    return wh.build_input(config, event, {})


def source_depth(source: PipelineRun) -> int:
    """How deep in a chain *source* is: 0 unless a chain trigger started it."""
    if source.trigger_type != TRIGGER_PIPELINE:
        return 0
    depth = (source.trigger_payload or {}).get("depth")
    return depth if isinstance(depth, int) and not isinstance(depth, bool) and depth > 0 else 1


def next_depth(source: PipelineRun) -> int:
    """``depth`` of the run a finished *source* starts; over :data:`MAX_DEPTH` queues nothing."""
    return source_depth(source) + 1


def idempotency_key(trigger_id: UUID, source_run_id: UUID) -> str:
    return f"pipeline:{trigger_id}:{source_run_id}"


def trigger_payload(trigger_id: UUID, source: PipelineRun, depth: int) -> dict:
    return {
        "trigger_id": str(trigger_id),
        "source_run_id": str(source.id),
        "source_pipeline_id": str(source.def_id),
        "source_status": source.status,
        "depth": depth,
    }


# ---------------------------------------------------------------------------
# firing (E1)
# ---------------------------------------------------------------------------

# Source runs handled per watchdog pass, over all chain triggers; the rest
# wait for the next pass (5 s).
_BATCH = 50

ERROR_SOURCE_ARCHIVED = "source pipeline archived"
ERROR_SOURCE_MISSING = "source pipeline not found in this room"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def cursor_position(trigger: PipelineTrigger) -> tuple[datetime, Optional[UUID]]:
    """``(after, after_run_id)``: source runs finished later are still to handle.

    A new trigger starts at its ``created_at``: runs of A that finished
    before the trigger existed start nothing.
    """
    cursor = trigger.cursor or {}
    after = _parse(cursor.get("after"))
    if after is None:
        created = trigger.created_at
        after = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
        return after, None
    return after, _uuid(cursor.get("after_run_id"))


def _move_cursor(trigger: PipelineTrigger, finished_at: datetime, run_id: Optional[UUID]) -> None:
    cursor = dict(trigger.cursor or {})
    cursor["after"] = wh._iso(finished_at)
    cursor["after_run_id"] = str(run_id) if run_id else None
    trigger.cursor = cursor


def set_enabled(trigger: PipelineTrigger, enabled: bool, now: Optional[datetime] = None) -> None:
    """Turn a chain trigger on or off (R7): turned on, it does not catch up on
    the runs of A that finished while it was off."""
    now = now or _now()
    if enabled and not trigger.enabled:
        _move_cursor(trigger, now, None)
        trigger.last_error = None
    trigger.enabled = enabled
    trigger.updated_at = now


def _record(trigger: PipelineTrigger, now: datetime, result: str, source: PipelineRun, *,
            detail: Optional[str] = None, run_id: Optional[UUID] = None,
            window: Optional[dict] = None) -> None:
    """The outcome of the last source run, for the UI (next to a webhook's
    ``last_delivery``)."""
    cursor = dict(trigger.cursor or {})
    cursor["last_event"] = {
        "at": wh._iso(now), "result": result, "detail": detail,
        "source_run_id": str(source.id), "source_status": source.status,
        "run_id": str(run_id) if run_id else None,
    }
    if window is not None:
        cursor["window"] = window
    trigger.cursor = cursor
    trigger.updated_at = now


async def _report(trigger: PipelineTrigger, pdef: PipelineDef, source_name: Optional[str],
                  error: str, db: AsyncSession) -> None:
    """One chat line. The error may quote A's outputs (agent-written text):
    the chat gets no detail, the trigger's ``last_error`` has it."""
    from app.core.pipelines.triggers import _report_failure

    after = f' after "{source_name}"' if source_name else ""
    await _report_failure(
        trigger, pdef, error, db,
        content=(f'Run of pipeline "{pdef.name}"{after} did not start. '
                 "See the trigger in the Pipelines tab."),
    )


async def _set_error(db: AsyncSession, trigger: PipelineTrigger, pdef: PipelineDef,
                     source_name: Optional[str], error: str) -> None:
    """Commit *error* on the trigger; the chat hears about each new one once."""
    error = error[:2000]
    previous = trigger.last_error
    trigger.last_error = error
    db.add(trigger)
    await db.commit()
    if error != previous:
        await _report(trigger, pdef, source_name, error, db)


async def _next_source_run(db: AsyncSession, source_id: UUID, after: datetime,
                           after_run_id: Optional[UUID]) -> Optional[PipelineRun]:
    later = PipelineRun.finished_at > after
    if after_run_id is not None:
        later = or_(later, and_(PipelineRun.finished_at == after, PipelineRun.id > after_run_id))
    return (
        await db.execute(
            select(PipelineRun)
            .where(
                PipelineRun.def_id == source_id,
                PipelineRun.status.in_(RUN_TERMINAL_STATUSES),
                PipelineRun.finished_at.is_not(None),
                later,
            )
            .order_by(PipelineRun.finished_at, PipelineRun.id)
            .limit(1)
        )
    ).scalars().first()


async def _step(db: AsyncSession, trigger_id: UUID, now: datetime) -> bool:
    """Handle the next finished source run of one trigger; False when none is due."""
    from app.core.pipelines import runs as engine

    trigger = (
        await db.execute(
            select(PipelineTrigger).where(PipelineTrigger.id == trigger_id)
            .with_for_update(skip_locked=True).execution_options(populate_existing=True)
        )
    ).scalars().first()
    if trigger is None or not trigger.enabled or trigger.type != TRIGGER_PIPELINE_FINISHED:
        await db.commit()
        return False
    pdef = await db.get(PipelineDef, trigger.def_id)
    if pdef is None or pdef.archived_at is not None:
        await db.commit()
        return False
    config = config_from(trigger)

    source_id = _uuid(config["source_pipeline_id"])
    source_def = await db.get(PipelineDef, source_id) if source_id else None
    if source_def is None or source_def.room_id != pdef.room_id:
        if trigger.last_error != ERROR_SOURCE_MISSING:
            await _set_error(db, trigger, pdef, None, ERROR_SOURCE_MISSING)
        else:
            await db.commit()
        return False
    if source_def.archived_at is not None:
        # R7: the trigger stays; it fires again if A comes back.
        if trigger.last_error != ERROR_SOURCE_ARCHIVED:
            await _set_error(db, trigger, pdef, source_def.name, ERROR_SOURCE_ARCHIVED)
        else:
            await db.commit()
        return False
    if trigger.last_error in (ERROR_SOURCE_ARCHIVED, ERROR_SOURCE_MISSING):
        trigger.last_error = None
        db.add(trigger)

    after, after_run_id = cursor_position(trigger)
    source = await _next_source_run(db, source_def.id, after, after_run_id)
    if source is None:
        await db.commit()
        return False

    # Whatever happens below, this source run is handled once (R6, R8: a
    # refused run is not retried).
    _move_cursor(trigger, source.finished_at, source.id)
    db.add(trigger)
    source_name = source_def.name

    if source.status == RUN_SKIPPED:  # R2: never started, not an event
        await db.commit()
        return True
    if source.status not in config["statuses"]:
        _record(trigger, now, RESULT_STATUS, source, detail=source.status)
        await db.commit()
        return True

    depth = next_depth(source)
    if depth > MAX_DEPTH:
        _record(trigger, now, RESULT_TOO_DEEP, source, detail=str(depth))
        await _set_error(db, trigger, pdef, source_name,
                         f"chain too deep: this run would be step {depth} of a chain, "
                         f"at most {MAX_DEPTH} pipelines run one after another")
        return True

    try:
        event = await build_event(source, db)
    except EventTooLarge as exc:
        _record(trigger, now, RESULT_EVENT_TOO_LARGE, source, detail=str(exc.size))
        await _set_error(db, trigger, pdef, source_name, str(exc))
        return True

    skip = skip_reason(config, source.status, event)
    if skip is not None:
        _record(trigger, now, skip[0], source, detail=skip[1])
        await db.commit()
        return True

    key = idempotency_key(trigger.id, source.id)
    existing = await wh._existing_run(db, pdef.id, key)
    if existing is not None:
        _record(trigger, now, RESULT_DUPLICATE, source, run_id=existing.id)
        await db.commit()
        return True

    window = wh._window(trigger, now)
    if window["runs"] >= config["max_runs_per_hour"]:
        _record(trigger, now, RESULT_RATE_LIMITED, source, window=window)
        await _set_error(db, trigger, pdef, source_name,
                         f"rate limit: {config['max_runs_per_hour']} runs an hour already queued")
        return True

    window = {**window, "runs": window["runs"] + 1}
    _record(trigger, now, RESULT_QUEUED, source, window=window)
    db.add(trigger)
    try:
        # create_run commits the trigger's cursor with the run, and only then
        # releases the row lock.
        run, created = await engine.create_run(
            pdef, db,
            run_input=build_input(config, event),
            trigger_type=TRIGGER_PIPELINE,
            created_by=trigger.created_by,
            idempotency_key=key,
            trigger_payload=trigger_payload(trigger.id, source, depth),
        )
    except engine.RunInputError as exc:
        window = {**window, "runs": window["runs"] - 1}
        _record(trigger, now, RESULT_INVALID_INPUT, source, window=window)
        await _set_error(db, trigger, pdef, source_name, "; ".join(exc.errors))
        return True
    except IntegrityError:
        # Another worker queued it between our check and the insert.
        await db.rollback()
        return True

    trigger = await db.get(PipelineTrigger, trigger_id)
    if trigger is not None:
        trigger.last_run_id = run.id
        trigger.last_fired_at = now
        trigger.last_error = None
        _record(trigger, now, RESULT_QUEUED if created else RESULT_DUPLICATE, source, run_id=run.id)
        db.add(trigger)
        await db.commit()
    logger.info("pipelines: chain trigger %s queued run %s after run %s", trigger_id, run.id, source.id)
    return True


async def _skip_broken(db: AsyncSession, trigger_id: UUID) -> None:
    """After an internal error: move the trigger past the run it failed on, so
    the same run does not fail every pass."""
    trigger = await db.get(PipelineTrigger, trigger_id)
    if trigger is None:
        return
    config = config_from(trigger)
    source_id = _uuid(config["source_pipeline_id"])
    if source_id is None:
        return
    after, after_run_id = cursor_position(trigger)
    source = await _next_source_run(db, source_id, after, after_run_id)
    if source is None:
        await db.commit()
        return
    _move_cursor(trigger, source.finished_at, source.id)
    trigger.last_error = "the run could not be queued (internal error)"
    db.add(trigger)
    await db.commit()


async def fire_chain_triggers(db: AsyncSession, now: Optional[datetime] = None) -> int:
    """Handle finished source runs of every enabled chain trigger (up to a
    batch); return how many source runs were handled."""
    trigger_ids = (
        await db.execute(
            select(PipelineTrigger.id)
            .join(PipelineDef, PipelineDef.id == PipelineTrigger.def_id)
            .where(
                PipelineTrigger.type == TRIGGER_PIPELINE_FINISHED,
                PipelineTrigger.enabled.is_(True),
                PipelineDef.archived_at.is_(None),
            )
            .order_by(PipelineTrigger.id)
        )
    ).scalars().all()
    await db.commit()
    handled = 0
    for trigger_id in trigger_ids:
        while handled < _BATCH:
            try:
                if not await _step(db, trigger_id, now or _now()):
                    break
            except Exception:
                logger.exception("pipelines: chain trigger %s failed", trigger_id)
                await db.rollback()
                try:
                    await _skip_broken(db, trigger_id)
                except Exception:
                    logger.exception("pipelines: could not move chain trigger %s on", trigger_id)
                    await db.rollback()
                    break
            handled += 1
        if handled >= _BATCH:
            break
    return handled


# ---------------------------------------------------------------------------
# API (E2): source, loops, output
# ---------------------------------------------------------------------------


async def room_edges(db: AsyncSession, room_id: UUID, *,
                     exclude_trigger_id: Optional[UUID] = None) -> list[tuple[UUID, UUID, PipelineTrigger]]:
    """``(source, target, trigger)`` for every chain trigger of the room's
    pipelines that are not archived; disabled ones count (turning one on
    must not close a loop)."""
    rows = (
        await db.execute(
            select(PipelineTrigger)
            .join(PipelineDef, PipelineDef.id == PipelineTrigger.def_id)
            .where(
                PipelineDef.room_id == room_id,
                PipelineDef.archived_at.is_(None),
                PipelineTrigger.type == TRIGGER_PIPELINE_FINISHED,
            )
            .order_by(PipelineTrigger.created_at, PipelineTrigger.id)
        )
    ).scalars().all()
    edges = []
    for trig in rows:
        if exclude_trigger_id is not None and trig.id == exclude_trigger_id:
            continue
        source = _uuid((trig.config or {}).get("source_pipeline_id"))
        if source is not None:
            edges.append((source, trig.def_id, trig))
    return edges


def find_loop(edges: list[tuple[UUID, UUID, Any]], source: UUID, target: UUID) -> Optional[list[UUID]]:
    """The loop a new edge *source* → *target* would close, as pipeline ids
    ``[source, target, …, source]``; None when it closes none (R4 a)."""
    if source == target:
        return [source, source]
    nexts: dict[UUID, list[UUID]] = {}
    for s, t, _trig in edges:
        nexts.setdefault(s, []).append(t)
    parent: dict[UUID, Optional[UUID]] = {target: None}
    queue = [target]
    while queue:
        node = queue.pop(0)
        if node == source:
            path = [node]
            while parent[path[-1]] is not None:
                path.append(parent[path[-1]])
            return [source] + list(reversed(path))
        for nxt in nexts.get(node, []):
            if nxt not in parent:
                parent[nxt] = node
                queue.append(nxt)
    return None


def loop_message(loop: list[UUID], names: Mapping[UUID, str]) -> str:
    return "trigger would form a loop: " + " → ".join(names.get(i, str(i)) for i in loop)


async def loop_error(db: AsyncSession, room_id: UUID, source_id: UUID, target_id: UUID, *,
                     exclude_trigger_id: Optional[UUID] = None) -> Optional[tuple[str, list[UUID]]]:
    """The message and the loop a link *source_id* → *target_id* would close
    in the room's chain graph (R4 a), or None. The API and ChatMaster's
    proposals share it."""
    edges = await room_edges(db, room_id, exclude_trigger_id=exclude_trigger_id)
    loop = find_loop(edges, source_id, target_id)
    if loop is None:
        return None
    names = dict((
        await db.execute(select(PipelineDef.id, PipelineDef.name).where(PipelineDef.id.in_(set(loop))))
    ).all())
    return loop_message(loop, names), loop


def describe(config: Mapping[str, Any], source_name: Optional[str]) -> str:
    """One line for ChatMaster: ``after 'A' (succeeded, partial), …``."""
    statuses = list(config.get("statuses") or DEFAULT_STATUSES)
    filters = config.get("filters") or []
    name = repr(source_name) if source_name else f"pipeline {config.get('source_pipeline_id')}"
    text = f"after {name} ends {'/'.join(statuses)}"
    if filters:
        text += f", {len(filters)} filter(s)"
    if config.get("input_map"):
        text += ", input from its run (input_map)"
    limit = config.get("max_runs_per_hour") or DEFAULT_MAX_RUNS_PER_HOUR
    return text + f", at most {limit} runs/hour"


def retarget(trigger: PipelineTrigger, now: Optional[datetime] = None) -> None:
    """A new source: listen from now on, not to the new source's past runs."""
    now = now or _now()
    _move_cursor(trigger, now, None)
    cursor = dict(trigger.cursor or {})
    cursor.pop("last_event", None)
    trigger.cursor = cursor
    trigger.last_error = None


def chain_out(trigger: PipelineTrigger, source: Optional[PipelineDef]) -> dict:
    config = config_from(trigger)
    return {
        "id": str(trigger.id),
        "pipeline_id": str(trigger.def_id),
        "type": trigger.type,
        "source_pipeline_id": config["source_pipeline_id"],
        "source_pipeline": (
            {"id": str(source.id), "name": source.name, "archived": source.archived_at is not None}
            if source is not None else None
        ),
        "statuses": config["statuses"],
        "filters": config["filters"],
        "input_map": config["input_map"],
        "input": config["input"],
        "max_runs_per_hour": config["max_runs_per_hour"],
        "enabled": trigger.enabled,
        "last_event": (trigger.cursor or {}).get("last_event"),
        "last_fired_at": trigger.last_fired_at,
        "last_run_id": str(trigger.last_run_id) if trigger.last_run_id else None,
        "last_error": trigger.last_error,
        "created_by": str(trigger.created_by) if trigger.created_by else None,
        "created_at": trigger.created_at,
        "updated_at": trigger.updated_at,
    }


async def downstream(db: AsyncSession, room_id: UUID) -> dict[UUID, list[dict]]:
    """Per source pipeline: the pipelines its end starts, for both sides of
    the link in the UI."""
    edges = await room_edges(db, room_id)
    if not edges:
        return {}
    names = dict((
        await db.execute(
            select(PipelineDef.id, PipelineDef.name)
            .where(PipelineDef.id.in_({t for _s, t, _x in edges}))
        )
    ).all())
    out: dict[UUID, list[dict]] = {}
    for source, target, trig in edges:
        out.setdefault(source, []).append({
            "pipeline_id": str(target),
            "pipeline_name": names.get(target),
            "trigger_id": str(trig.id),
            "enabled": trig.enabled,
            "statuses": config_from(trig)["statuses"],
        })
    return out


__all__ = [
    "CHAIN_STATUSES", "DEFAULT_STATUSES", "DEFAULT_MAX_RUNS_PER_HOUR", "MAX_DEPTH",
    "MAX_EVENT_BYTES", "ChainConfigError", "EventTooLarge", "normalize_config",
    "config_from", "make_event", "check_event_size", "build_event", "skip_reason",
    "build_input", "source_depth", "next_depth", "idempotency_key", "trigger_payload",
    "cursor_position", "set_enabled", "fire_chain_triggers", "room_edges", "find_loop",
    "loop_message", "loop_error", "describe", "retarget", "chain_out", "downstream",
]
