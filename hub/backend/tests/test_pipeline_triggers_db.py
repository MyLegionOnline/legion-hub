"""Cron triggers of pipelines against PostgreSQL (internal design notes E8).

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_triggers_db.py
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from app.core.pipelines import runs as engine
from app.core.pipelines import triggers as ptriggers
from app.models.message import Message
from app.models.pipeline import (
    RUN_QUEUED,
    RUN_RUNNING,
    TRIGGER_CRON,
    TRIGGER_MANUAL,
    PipelineRun,
    PipelineTrigger,
)
from tests.test_pipeline_api_db import client  # noqa: F401 — fixture
from tests.test_pipeline_runs_db import DB_URL, _pipeline, _room, db, dispatched  # noqa: F401
from tests.test_pipeline_runs_db import pytestmark  # noqa: F401 — db marks

UTC = timezone.utc

SPEC = {
    "input_schema": {"type": "object", "required": ["topic"],
                     "properties": {"topic": {"type": "string"}}},
    "roles": {"dev": {"description": "Writes"}},
    "nodes": [{"key": "write", "type": "agent", "role": "dev", "prompt": "Write {{input.topic}}"}],
}


def _utc(*a) -> datetime:
    return datetime(*a, tzinfo=UTC)


@pytest_asyncio.fixture(autouse=True)
async def _quiet_other_triggers(db):  # noqa: F811
    """Triggers left by earlier tests in the shared test DB must not fire here."""
    await db.execute(text("UPDATE pipeline_trigger SET enabled = false"))
    await db.commit()
    yield


async def _setup(db, expr="0 9 * * *", next_fire_at=None, tz="UTC"):  # noqa: F811
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, SPEC)
    trig = PipelineTrigger(
        def_id=pdef.id, type=TRIGGER_CRON,
        config={"cron": expr, "timezone": tz, "input": {"topic": "news"}},
        next_fire_at=next_fire_at, created_by=user_id,
    )
    db.add(trig)
    await db.commit()
    return pdef, trig, user_id


async def _runs(db, pdef) -> list[PipelineRun]:  # noqa: F811
    return list((
        await db.execute(
            select(PipelineRun).where(PipelineRun.def_id == pdef.id).order_by(PipelineRun.queued_at)
            .execution_options(populate_existing=True)
        )
    ).scalars().all())


async def test_due_trigger_queues_one_run_at_its_slot(db, dispatched):  # noqa: F811
    pdef, trig, user_id = await _setup(db, next_fire_at=_utc(2026, 12, 7, 9, 0))
    now = _utc(2026, 12, 7, 9, 0, 3)

    assert await ptriggers.fire_due_triggers(db, now) == 1
    runs = await _runs(db, pdef)
    assert len(runs) == 1
    run = runs[0]
    assert run.trigger_type == TRIGGER_CRON and run.status == RUN_RUNNING
    assert run.idempotency_key == f"cron:{trig.id}:2026-12-07T09:00:00Z"
    assert run.queued_at == _utc(2026, 12, 7, 9, 0)
    assert run.input == {"topic": "news"} and run.created_by == user_id
    assert run.trigger_payload == {"trigger_id": str(trig.id), "scheduled_at": "2026-12-07T09:00:00Z"}

    await db.refresh(trig)
    assert trig.next_fire_at == _utc(2026, 12, 8, 9, 0)
    assert trig.last_run_id == run.id and trig.last_fired_at == now and trig.last_error is None

    # Nothing is due any more.
    assert await ptriggers.fire_due_triggers(db, now) == 0
    assert len(await _runs(db, pdef)) == 1


async def test_missed_fires_queue_only_the_latest(db, dispatched):  # noqa: F811
    pdef, trig, _ = await _setup(db, next_fire_at=_utc(2026, 12, 1, 9, 0))
    now = _utc(2026, 12, 7, 12, 0)

    assert await ptriggers.fire_due_triggers(db, now) == 1
    runs = await _runs(db, pdef)
    assert len(runs) == 1
    assert runs[0].queued_at == _utc(2026, 12, 7, 9, 0)
    assert runs[0].trigger_payload["missed"] == 6
    await db.refresh(trig)
    assert trig.next_fire_at == _utc(2026, 12, 8, 9, 0)


async def test_zone_of_the_trigger_is_used(db, dispatched):  # noqa: F811
    pdef, trig, _ = await _setup(db, next_fire_at=_utc(2026, 12, 7, 6, 0), tz="Europe/Moscow")
    assert await ptriggers.fire_due_triggers(db, _utc(2026, 12, 7, 6, 0, 1)) == 1
    await db.refresh(trig)
    assert trig.next_fire_at == _utc(2026, 12, 8, 6, 0)  # 09:00 Moscow


async def test_a_queued_run_coalesces_the_next_slot(db, dispatched):  # noqa: F811
    pdef, trig, user_id = await _setup(db, expr="0 * * * *", next_fire_at=_utc(2026, 12, 7, 9, 0))
    # The room is busy with a manual run: the scheduled one waits in the queue.
    busy, _ = await engine.create_run(pdef, db, run_input={"topic": "manual"},
                                      trigger_type=TRIGGER_MANUAL, created_by=user_id)
    assert busy.status == RUN_RUNNING

    assert await ptriggers.fire_due_triggers(db, _utc(2026, 12, 7, 9, 0, 2)) == 1
    runs = await _runs(db, pdef)
    assert {r.trigger_type: r.status for r in runs} == {
        TRIGGER_MANUAL: RUN_RUNNING, TRIGGER_CRON: RUN_QUEUED,
    }

    # Next hour: the earlier scheduled run still waits — no second one.
    assert await ptriggers.fire_due_triggers(db, _utc(2026, 12, 7, 10, 0, 2)) == 1
    assert len(await _runs(db, pdef)) == 2
    await db.refresh(trig)
    assert trig.config["last_skip"] == {"scheduled_at": "2026-12-07T10:00:00Z",
                                        "reason": "previous_run_queued"}
    assert trig.next_fire_at == _utc(2026, 12, 7, 11, 0)


async def test_two_workers_fire_a_slot_once(db, dispatched):  # noqa: F811
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    pdef, trig, _ = await _setup(db, next_fire_at=_utc(2026, 12, 7, 9, 0))
    now = _utc(2026, 12, 7, 9, 0, 1)
    eng = create_async_engine(DB_URL, echo=False)
    factory = sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as s1, factory() as s2:
            fired = await asyncio.gather(
                ptriggers.fire_due_triggers(s1, now), ptriggers.fire_due_triggers(s2, now),
            )
    finally:
        await eng.dispose()
    assert sum(fired) == 1
    assert len(await _runs(db, pdef)) == 1


async def test_a_run_that_cannot_start_is_reported_once(db, dispatched):  # noqa: F811
    pdef, trig, _ = await _setup(db, expr="0 * * * *", next_fire_at=_utc(2026, 12, 7, 9, 0))
    await db.execute(text("UPDATE pipeline_role SET agent_id = NULL WHERE def_id = :d"),
                     {"d": str(pdef.id)})
    await db.commit()

    for hour in (9, 10):
        assert await ptriggers.fire_due_triggers(db, _utc(2026, 12, 7, hour, 0, 1)) == 1
    assert await _runs(db, pdef) == []
    await db.refresh(trig)
    assert trig.last_error == "roles.dev: no agent is assigned to this role"
    assert trig.next_fire_at == _utc(2026, 12, 7, 11, 0)
    events = (
        await db.execute(
            select(func.count()).select_from(Message).where(
                Message.room_id == pdef.room_id,
                Message.event_type == ptriggers.PIPELINE_TRIGGER_FAILED,
            )
        )
    ).scalar_one()
    assert events == 1


async def test_archived_and_disabled_do_not_fire(db, dispatched):  # noqa: F811
    pdef, trig, _ = await _setup(db, next_fire_at=_utc(2026, 12, 7, 9, 0))
    pdef.archived_at = _utc(2026, 12, 6)
    db.add(pdef)
    await db.commit()
    assert await ptriggers.fire_due_triggers(db, _utc(2026, 12, 7, 9, 1)) == 0

    pdef2, trig2, _ = await _setup(db, next_fire_at=_utc(2026, 12, 7, 9, 0))
    trig2.enabled = False
    db.add(trig2)
    await db.commit()
    assert await ptriggers.fire_due_triggers(db, _utc(2026, 12, 7, 9, 1)) == 0


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


async def test_trigger_api(client, db):  # noqa: F811
    from app.models.user import User

    base = client.room
    res = await client.post(f"{base}/pipelines", json={
        "name": "Digest", "spec": SPEC, "roles": {"dev": client.agent_id},
    })
    assert res.status_code == 201, res.text
    pid = res.json()["id"]

    res = await client.post(f"{base}/pipelines/schedule-preview", json={"cron": "0 9 * * *"})
    body = res.json()
    assert body["ok"] and body["timezone"] == "UTC" and len(body["next_fires"]) == 5
    assert all(t.endswith("T09:00:00Z") for t in body["next_fires"])
    res = await client.post(f"{base}/pipelines/schedule-preview", json={"cron": "* * * * *"})
    assert res.json()["ok"] is False and "5 minutes" in res.json()["error"]

    # The schedule is read in the saving user's zone (R17).
    room_user = (await db.execute(
        text("SELECT user_id FROM roomuserlink WHERE room_id = :r"),
        {"r": base.rsplit("/", 1)[-1]},
    )).scalar_one()
    user = await db.get(User, room_user)
    user.timezone = "Europe/Moscow"
    db.add(user)
    await db.commit()

    res = await client.post(f"{base}/pipelines/{pid}/triggers", json={"cron": "60 9 * * *"})
    assert res.status_code == 422 and res.json()["detail"]["errors"][0].startswith("cron:")
    res = await client.post(f"{base}/pipelines/{pid}/triggers", json={"cron": "0 9 * * *"})
    assert res.status_code == 422 and "topic" in res.json()["detail"]["errors"][0]

    res = await client.post(f"{base}/pipelines/{pid}/triggers",
                            json={"cron": "0  9 * * *", "input": {"topic": "ai"}})
    assert res.status_code == 201, res.text
    trig = res.json()
    assert trig["cron"] == "0 9 * * *" and trig["timezone"] == "Europe/Moscow"
    assert trig["enabled"] and len(trig["next_fires"]) == 5
    assert all(t.endswith("T06:00:00Z") for t in trig["next_fires"])
    tid = trig["id"]

    res = await client.patch(f"{base}/pipelines/{pid}/triggers/{tid}", json={"enabled": False})
    assert res.json()["enabled"] is False and res.json()["next_fire_at"] is None
    assert res.json()["next_fires"] == []
    res = await client.patch(f"{base}/pipelines/{pid}/triggers/{tid}",
                             json={"enabled": True, "cron": "30 8 * * 1", "input": {"topic": "ml"}})
    out = res.json()
    assert out["enabled"] and out["cron"] == "30 8 * * 1" and out["input"] == {"topic": "ml"}
    assert all(t.endswith("T05:30:00Z") for t in out["next_fires"])
    res = await client.patch(f"{base}/pipelines/{pid}/triggers/{tid}", json={"input": {}})
    assert res.status_code == 422

    assert [t["id"] for t in (await client.get(f"{base}/pipelines/{pid}/triggers")).json()] == [tid]

    # Archiving the pipeline stops its schedules.
    res = await client.delete(f"{base}/pipelines/{pid}")
    assert res.status_code == 204
    listed = (await client.get(f"{base}/pipelines/{pid}/triggers")).json()
    assert listed[0]["enabled"] is False and listed[0]["next_fire_at"] is None

    res = await client.delete(f"{base}/pipelines/{pid}/triggers/{tid}")
    assert res.status_code == 204
    assert (await client.get(f"{base}/pipelines/{pid}/triggers")).json() == []


async def test_user_timezone_setting(db):  # noqa: F811
    import httpx
    from fastapi import FastAPI

    from app.api import deps
    from app.api.v1 import users
    from app.db.session import get_session
    from app.models.user import User

    _room_id, user_id, _agent = await _room(db)
    user = await db.get(User, user_id)
    app = FastAPI()
    app.include_router(users.router, prefix="/api/v1/users")

    async def session_override():
        yield db

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[deps.get_current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        res = await c.put("/api/v1/users/me", json={"timezone": "Mars/Olympus"})
        assert res.status_code == 422
        res = await c.put("/api/v1/users/me", json={"timezone": "Europe/Berlin"})
        assert res.status_code == 200 and res.json()["timezone"] == "Europe/Berlin"
        res = await c.put("/api/v1/users/me", json={"timezone": ""})
        assert res.json()["timezone"] is None


# ---------------------------------------------------------------------------
# calendar rules (E10)
# ---------------------------------------------------------------------------


async def test_rule_trigger_fires_every_other_week(db, dispatched):  # noqa: F811
    pdef, trig, _ = await _setup(db, next_fire_at=_utc(2026, 12, 8, 10, 0))
    trig.config = {"rule": {"freq": "weekly", "interval": 2, "weekdays": ["TU"], "times": ["10:00"],
                            "start": "2026-12-07"},
                   "timezone": "UTC", "input": {"topic": "news"}}
    db.add(trig)
    await db.commit()

    assert await ptriggers.fire_due_triggers(db, _utc(2026, 12, 8, 10, 0, 2)) == 1
    runs = await _runs(db, pdef)
    assert len(runs) == 1 and runs[0].queued_at == _utc(2026, 12, 8, 10, 0)
    await db.refresh(trig)
    assert trig.next_fire_at == _utc(2026, 12, 22, 10, 0)


async def test_rule_that_ends_stops_firing(db, dispatched):  # noqa: F811
    pdef, trig, _ = await _setup(db, next_fire_at=_utc(2026, 12, 9, 9, 0))
    trig.config = {"rule": {"freq": "daily", "times": ["09:00"], "start": "2026-12-08",
                            "until": "2026-12-09"},
                   "timezone": "UTC", "input": {"topic": "news"}}
    db.add(trig)
    await db.commit()

    assert await ptriggers.fire_due_triggers(db, _utc(2026, 12, 9, 9, 0, 1)) == 1
    await db.refresh(trig)
    assert trig.next_fire_at is None and trig.enabled
    assert ptriggers.trigger_out(trig)["next_fires"] == []


async def test_rule_trigger_api(client, db):  # noqa: F811
    base = client.room
    res = await client.post(f"{base}/pipelines", json={
        "name": "Rules", "spec": SPEC, "roles": {"dev": client.agent_id},
    })
    assert res.status_code == 201, res.text
    pid = res.json()["id"]

    every_other_tue = {"freq": "weekly", "interval": 2, "weekdays": ["TU"], "times": ["10:00"], "count": 3}
    res = await client.post(f"{base}/pipelines/schedule-preview", json={"rule": every_other_tue})
    body = res.json()
    assert body["ok"], body
    assert body["rule"]["start"] and body["rule"]["count"] == 3 and body["rule"]["until"]
    assert body["rrule"].startswith("FREQ=WEEKLY;INTERVAL=2;BYDAY=TU")
    assert 1 <= len(body["next_fires"]) <= 3
    res = await client.post(f"{base}/pipelines/schedule-preview",
                            json={"rule": {"freq": "weekly", "times": ["10:00"]}})
    assert res.json()["ok"] is False and "weekday" in res.json()["error"]
    res = await client.post(f"{base}/pipelines/schedule-preview",
                            json={"cron": "0 9 * * *", "rule": every_other_tue})
    assert res.json()["ok"] is False and "not both" in res.json()["error"]

    res = await client.post(f"{base}/pipelines/{pid}/triggers",
                            json={"rule": {"freq": "monthly", "monthly": {"nth": 9}}, "input": {"topic": "x"}})
    assert res.status_code == 422 and res.json()["detail"]["errors"][0].startswith("rule:")

    rule = {"freq": "monthly", "monthly": {"last_workday": True}, "times": ["17:00"]}
    res = await client.post(f"{base}/pipelines/{pid}/triggers", json={"rule": rule, "input": {"topic": "ai"}})
    assert res.status_code == 201, res.text
    trig = res.json()
    assert trig["cron"] is None and trig["rule"]["monthly"] == {"last_workday": True}
    assert trig["rule"]["start"] and trig["rrule"] and len(trig["next_fires"]) == 5
    tid = trig["id"]

    # Back to cron: the rule goes away, and the other way round.
    res = await client.patch(f"{base}/pipelines/{pid}/triggers/{tid}", json={"cron": "0 9 * * 1-5"})
    out = res.json()
    assert out["cron"] == "0 9 * * 1-5" and out["rule"] is None
    res = await client.patch(f"{base}/pipelines/{pid}/triggers/{tid}",
                             json={"rule": {"freq": "daily", "interval": 3, "times": ["08:00"]}})
    out = res.json()
    assert out["cron"] is None and out["rule"]["interval"] == 3
    res = await client.patch(f"{base}/pipelines/{pid}/triggers/{tid}",
                             json={"rule": {"freq": "daily", "times": ["08:00"], "until": "2020-01-01"}})
    assert res.status_code == 422
