"""Chain triggers firing from the watchdog against PostgreSQL
(internal design notes E1).

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_chain_db.py
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest_asyncio
from sqlalchemy import select, text

from app.core.pipelines import chain
from app.core.pipelines import runs as engine
from app.core.pipelines.triggers import PIPELINE_TRIGGER_FAILED
from app.models.message import Message
from app.models.pipeline import (
    RUN_FAILED,
    RUN_SUCCEEDED,
    TRIGGER_MANUAL,
    TRIGGER_PIPELINE,
    TRIGGER_PIPELINE_FINISHED,
    PipelineRun,
    PipelineTrigger,
    PipelineVersion,
)
from app.models.task import TaskState
from tests.test_pipeline_runs_db import (  # noqa: F401 — fixtures
    _by,
    _finish_task,
    _pipeline,
    _room,
    _tasks,
    _tick,
    db,
    dispatched,
)
from tests.test_pipeline_runs_db import pytestmark  # noqa: F401 — db marks

UTC = timezone.utc

SOURCE_SPEC = {
    "roles": {"dev": {}},
    "nodes": [{"key": "check", "type": "agent", "role": "dev", "prompt": "Check the site"}],
}

TARGET_SPEC = {
    "input_schema": {"type": "object", "required": ["problems"],
                     "properties": {"problems": {"type": "array"},
                                    "channel": {"type": "string"},
                                    "source_status": {"type": "string"}}},
    "roles": {"dev": {}},
    "nodes": [{"key": "note", "type": "agent", "role": "dev", "prompt": "Note {{input.problems}}"}],
}

OPEN_SPEC = {
    "roles": {"dev": {}},
    "nodes": [{"key": "note", "type": "agent", "role": "dev", "prompt": "Note it"}],
}


def _now() -> datetime:
    return datetime.now(UTC)


@pytest_asyncio.fixture(autouse=True)
async def _quiet_other_triggers(db):  # noqa: F811
    """Triggers left by earlier tests in the shared test DB must not fire here."""
    await db.execute(text("UPDATE pipeline_trigger SET enabled = false"))
    await db.commit()
    yield


async def _setup(db, target_spec=OPEN_SPEC, **config):  # noqa: F811
    room_id, user_id, agent_id = await _room(db)
    source = await _pipeline(db, room_id, agent_id, SOURCE_SPEC, name="Site check")
    target = await _pipeline(db, room_id, agent_id, target_spec, name="Report")
    trig = PipelineTrigger(
        def_id=target.id, type=TRIGGER_PIPELINE_FINISHED,
        config=chain.normalize_config({"source_pipeline_id": str(source.id), **config},
                                      def_id=target.id),
        created_by=user_id,
        created_at=_now() - timedelta(seconds=30),
    )
    db.add(trig)
    await db.commit()
    return source, target, trig


async def _finished(db, source, status=RUN_SUCCEEDED, at=None, **fields) -> PipelineRun:  # noqa: F811
    """A run of the source that has already ended (no tasks)."""
    version = (
        await db.execute(select(PipelineVersion).where(PipelineVersion.def_id == source.id))
    ).scalars().first()
    at = at or _now()
    run = PipelineRun(
        def_id=source.id, version_id=version.id, room_id=source.room_id, status=status,
        trigger_type=fields.pop("trigger_type", TRIGGER_MANUAL),
        queued_at=at - timedelta(seconds=5), started_at=at - timedelta(seconds=4),
        finished_at=at, state={"nodes": {}}, **fields,
    )
    db.add(run)
    await db.commit()
    return run


async def _runs(db, pdef) -> list[PipelineRun]:  # noqa: F811
    return list((
        await db.execute(
            select(PipelineRun).where(PipelineRun.def_id == pdef.id).order_by(PipelineRun.queued_at)
            .execution_options(populate_existing=True)
        )
    ).scalars().all())


async def _fresh(db, trig) -> PipelineTrigger:  # noqa: F811
    await db.refresh(trig)
    return trig


async def test_finished_run_queues_the_next_pipeline_with_its_outputs(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(
        db, TARGET_SPEC,
        statuses=["succeeded", "partial"],
        filters=[{"path": "outputs.check.ok", "op": "eq", "value": False}],
        input={"channel": "ops"},
        input_map={"problems": "outputs.check.problems", "source_status": "run.status"},
    )
    a, _ = await engine.create_run(source, db, run_input={}, trigger_type=TRIGGER_MANUAL)
    await _finish_task(db, _by(await _tasks(db, a), "check"),
                       output={"ok": False, "problems": ["disk 95%"]})
    a = await _tick(db, a)
    assert a.status == RUN_SUCCEEDED and a.finished_at is not None

    assert await chain.fire_chain_triggers(db) == 1
    runs = await _runs(db, target)
    assert len(runs) == 1
    b = runs[0]
    assert b.trigger_type == TRIGGER_PIPELINE
    assert b.input == {"channel": "ops", "problems": ["disk 95%"], "source_status": "succeeded"}
    assert b.idempotency_key == f"pipeline:{trig.id}:{a.id}"
    assert b.trigger_payload == {
        "trigger_id": str(trig.id), "source_run_id": str(a.id),
        "source_pipeline_id": str(source.id), "source_status": "succeeded", "depth": 1,
    }
    trig = await _fresh(db, trig)
    assert trig.last_run_id == b.id and trig.last_error is None
    assert trig.cursor["last_event"]["result"] == chain.RESULT_QUEUED
    assert trig.cursor["last_event"]["run_id"] == str(b.id)
    assert trig.cursor["after_run_id"] == str(a.id)
    assert trig.cursor["window"]["runs"] == 1

    # Nothing new: the next pass queues nothing.
    assert await chain.fire_chain_triggers(db) == 0
    assert len(await _runs(db, target)) == 1


async def test_filter_that_does_not_hold_queues_nothing(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(
        db, filters=[{"path": "run.status", "op": "eq", "value": "partial"}],
    )
    await _finished(db, source)
    assert await chain.fire_chain_triggers(db) == 1
    assert await _runs(db, target) == []
    trig = await _fresh(db, trig)
    assert trig.cursor["last_event"]["result"] == chain.RESULT_FILTERED
    assert trig.cursor["last_event"]["detail"] == "run.status eq"
    assert trig.last_error is None


async def test_status_not_listened_to_queues_nothing(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(db)  # statuses default: succeeded
    failed = await _finished(db, source, status=RUN_FAILED)
    assert await chain.fire_chain_triggers(db) == 1
    assert await _runs(db, target) == []
    trig = await _fresh(db, trig)
    assert trig.cursor["last_event"] == {
        **trig.cursor["last_event"], "result": chain.RESULT_STATUS, "detail": "failed",
        "source_run_id": str(failed.id),
    }

    # Listening to failed too: the next failure queues a run.
    trig.config = {**trig.config, "statuses": ["succeeded", "failed"]}
    db.add(trig)
    await db.commit()
    await _finished(db, source, status=RUN_FAILED)
    assert await chain.fire_chain_triggers(db) == 1
    assert len(await _runs(db, target)) == 1


async def test_no_duplicate_after_a_restart(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(db)
    a = await _finished(db, source)
    assert await chain.fire_chain_triggers(db) == 1
    assert len(await _runs(db, target)) == 1

    # The cursor is lost (a crash after queueing, before the cursor stuck):
    # the run is seen again and recognised by its idempotency key.
    trig = await _fresh(db, trig)
    trig.cursor = {}
    db.add(trig)
    await db.commit()
    assert await chain.fire_chain_triggers(db) == 1
    assert len(await _runs(db, target)) == 1
    trig = await _fresh(db, trig)
    assert trig.cursor["last_event"]["result"] == chain.RESULT_DUPLICATE
    assert trig.cursor["after_run_id"] == str(a.id)


async def test_chain_deeper_than_three_is_cut(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(db)
    await _finished(db, source, trigger_type=TRIGGER_PIPELINE,
                    trigger_payload={"depth": chain.MAX_DEPTH})
    assert await chain.fire_chain_triggers(db) == 1
    assert await _runs(db, target) == []
    trig = await _fresh(db, trig)
    assert trig.cursor["last_event"]["result"] == chain.RESULT_TOO_DEEP
    assert "chain too deep" in trig.last_error

    # Depth 2 still passes, as step 3.
    await _finished(db, source, trigger_type=TRIGGER_PIPELINE, trigger_payload={"depth": 2})
    assert await chain.fire_chain_triggers(db) == 1
    runs = await _runs(db, target)
    assert len(runs) == 1 and runs[0].trigger_payload["depth"] == 3
    trig = await _fresh(db, trig)
    assert trig.last_error is None


async def test_runs_an_hour_are_limited(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(db, max_runs_per_hour=2)
    base = _now()
    for i in range(3):
        await _finished(db, source, at=base + timedelta(milliseconds=i))
    assert await chain.fire_chain_triggers(db) == 3
    assert len(await _runs(db, target)) == 2
    trig = await _fresh(db, trig)
    assert trig.cursor["last_event"]["result"] == chain.RESULT_RATE_LIMITED
    assert "rate limit" in trig.last_error


async def test_runs_finished_before_the_trigger_start_nothing(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(db)
    await _finished(db, source, at=trig.created_at - timedelta(minutes=5))
    assert await chain.fire_chain_triggers(db) == 0
    assert await _runs(db, target) == []


async def test_disabled_trigger_does_not_catch_up(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(db)
    chain.set_enabled(trig, False)
    db.add(trig)
    await db.commit()
    await _finished(db, source)
    assert await chain.fire_chain_triggers(db) == 0

    chain.set_enabled(trig, True)
    db.add(trig)
    await db.commit()
    assert await chain.fire_chain_triggers(db) == 0
    assert await _runs(db, target) == []

    await _finished(db, source)
    assert await chain.fire_chain_triggers(db) == 1
    assert len(await _runs(db, target)) == 1


async def test_input_that_does_not_fit_is_reported_once(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(db, TARGET_SPEC)  # no "problems" mapped
    await _finished(db, source)
    await _finished(db, source, at=_now() + timedelta(milliseconds=1))
    assert await chain.fire_chain_triggers(db) == 2
    assert await _runs(db, target) == []
    trig = await _fresh(db, trig)
    assert trig.cursor["last_event"]["result"] == chain.RESULT_INVALID_INPUT
    assert "problems" in trig.last_error
    assert trig.cursor["window"]["runs"] == 0
    notes = (
        await db.execute(
            select(Message).where(
                Message.room_id == target.room_id,
                Message.event_type == PIPELINE_TRIGGER_FAILED,
            )
        )
    ).scalars().all()
    assert len(notes) == 1
    assert "problems" not in notes[0].content and '"Report" after "Site check"' in notes[0].content


async def test_archived_source_keeps_the_trigger_with_an_error(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(db)
    source.archived_at = _now()
    db.add(source)
    await db.commit()
    await _finished(db, source)
    assert await chain.fire_chain_triggers(db) == 0
    trig = await _fresh(db, trig)
    assert trig.enabled and trig.last_error == chain.ERROR_SOURCE_ARCHIVED
    assert await _runs(db, target) == []

    # Back from the archive: the waiting run fires.
    source.archived_at = None
    db.add(source)
    await db.commit()
    assert await chain.fire_chain_triggers(db) == 1
    assert len(await _runs(db, target)) == 1
    trig = await _fresh(db, trig)
    assert trig.last_error is None


async def test_skipped_source_run_is_not_an_event(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(db, statuses=list(chain.CHAIN_STATUSES))
    from app.models.pipeline import RUN_SKIPPED

    skipped = await _finished(db, source, status=RUN_SKIPPED)
    assert await chain.fire_chain_triggers(db) == 1
    assert await _runs(db, target) == []
    trig = await _fresh(db, trig)
    assert "last_event" not in trig.cursor
    assert trig.cursor["after_run_id"] == str(skipped.id)


async def test_failed_task_run_end_to_end(db, dispatched):  # noqa: F811
    source, target, trig = await _setup(db, statuses=["failed"],
                                        input_map={"why": "run.nodes_by_key.check.status"})
    a, _ = await engine.create_run(source, db, run_input={}, trigger_type=TRIGGER_MANUAL)
    await _finish_task(db, _by(await _tasks(db, a), "check"), state=TaskState.FAILED)
    a = await _tick(db, a)
    assert a.status == RUN_FAILED
    assert await chain.fire_chain_triggers(db) == 1
    runs = await _runs(db, target)
    assert len(runs) == 1 and runs[0].input == {"why": "failed"}
