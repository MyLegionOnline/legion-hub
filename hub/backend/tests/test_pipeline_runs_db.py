"""Pipeline run engine against PostgreSQL (internal design notes E3).

Dispatch to agents is stubbed: the tests drive the tasks by hand (complete,
fail, approve) and check what the engine writes — tasks per node and per group
copy, Inputs, the room queue, status, retries, timeouts, cancel.

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_runs_db.py
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import AsyncGenerator

import pytest
import pytest_asyncio

from app.core.pipelines import runs as engine
from app.core.pipelines.spec import validate_spec
from app.models.pipeline import (
    RUN_CANCELLED,
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_QUEUED,
    RUN_RUNNING,
    RUN_SUCCEEDED,
    PipelineDef,
    PipelineRole,
    PipelineRun,
    PipelineVersion,
)
from app.models.task import DispatchStatus, Task, TaskState

DB_URL = os.environ.get("DATABASE_URL", "")
needs_db = pytest.mark.skipif(
    not DB_URL or "test" not in DB_URL.rsplit("/", 1)[-1],
    reason="needs DATABASE_URL pointing at a *test* database",
)
pytestmark = [pytest.mark.db, needs_db, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def db() -> AsyncGenerator:
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker
    from sqlmodel import SQLModel

    import app.models  # noqa: F401 — register every table

    eng = create_async_engine(DB_URL, echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await eng.dispose()


@pytest.fixture
def dispatched(monkeypatch):
    """Stub the agent side: a dispatch only marks the task as running."""
    calls: list[uuid.UUID] = []

    async def fake_dispatch(task, room_id, db, **kw):
        calls.append(task.id)
        task.dispatch_status = DispatchStatus.DISPATCHED
        task.state = TaskState.IN_PROGRESS
        db.add(task)
        await db.commit()
        return "scheduled"

    async def fake_prepare(task, db, **kw):
        return None

    async def no_refusal(room_id, db):
        return None

    async def no_wake(run, db):
        return None

    async def no_branch(run, db):
        return None  # E4 git is covered in test_pipeline_git_db.py

    import app.core.proxy_session as ps
    import app.core.room_storage as rs
    import app.core.task_restart as tr

    monkeypatch.setattr(ps, "request_task_dispatch", fake_dispatch)
    monkeypatch.setattr(tr, "request_task_dispatch", fake_dispatch)
    monkeypatch.setattr(tr, "prepare_task_dispatch", fake_prepare)
    monkeypatch.setattr(rs, "room_storage_refusal", no_refusal)
    monkeypatch.setattr(engine, "_wake_workspace", no_wake)
    monkeypatch.setattr(engine, "_ensure_branch", no_branch)
    return calls


async def _room(db) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    from sqlalchemy import text

    room_id, user_id, agent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await db.execute(text(
        'INSERT INTO "user" (id, email, hashed_password, is_active, two_factor_enabled) '
        "VALUES (:id, :email, 'x', true, false)"), {"id": str(user_id), "email": f"{user_id}@t.com"})
    await db.execute(text(
        "INSERT INTO room (id, name, type, room_type, has_coordinator, creator_id, state) "
        "VALUES (:id, 'test', 'group', 'group', false, :cid, 'PLANNING')"),
        {"id": str(room_id), "cid": str(user_id)})
    await db.execute(text(
        "INSERT INTO agent (id, nickname, agent_uid, agent_type, status, version, "
        "update_policy, short_description, owner_id, token) "
        "VALUES (:id, 'a', :uid, 'internal', 'offline', '1', 'manual', '', :oid, :tok)"),
        {"id": str(agent_id), "uid": f"t-{agent_id}", "oid": str(user_id), "tok": f"k-{agent_id}"})
    await db.execute(text("INSERT INTO roomagentlink (room_id, agent_id) VALUES (:r, :a)"),
                     {"r": str(room_id), "a": str(agent_id)})
    await db.commit()
    return room_id, user_id, agent_id


async def _pipeline(db, room_id, agent_id, spec: dict, name="p") -> PipelineDef:
    result = validate_spec(spec)
    assert result.ok, result.errors
    pdef = PipelineDef(room_id=room_id, name=name)
    db.add(pdef)
    await db.flush()
    db.add(PipelineVersion(def_id=pdef.id, version=1, spec=result.spec))
    for role in result.spec.get("roles") or {}:
        db.add(PipelineRole(def_id=pdef.id, role_key=role, agent_id=agent_id))
    await db.commit()
    return pdef


async def _tasks(db, run) -> list[Task]:
    return await engine.run_tasks(run.id, db)


def _by(tasks, key, index=None) -> Task:
    found = [t for t in tasks if t.pipeline_node_key == key and t.pipeline_item_index == index
             and t.state != TaskState.CONTINUED]
    assert len(found) == 1, (key, index, [(t.pipeline_node_key, t.pipeline_item_index) for t in tasks])
    return found[0]


async def _finish_task(db, task: Task, state=TaskState.COMPLETED, output=None, **fields) -> None:
    """What a session close does: final state, then unblock and publish dependents."""
    from app.core.task_deps import publish_unblocked_tasks, try_unblock_tasks

    task.state = state
    if output is not None:
        task.output = output
    for k, v in fields.items():
        setattr(task, k, v)
    db.add(task)
    await db.commit()
    if state in (TaskState.COMPLETED, TaskState.APPROVED):
        ready = await try_unblock_tasks(task.id, db)
        await db.commit()
        await publish_unblocked_tasks(ready, task.room_id, db, source="test", unblocked_by=task.id)
        await db.commit()


async def _tick(db, run) -> PipelineRun:
    from app.core.task_deps import apply_dependency_skips

    await engine.reconcile_run(run.id, db)
    await apply_dependency_skips(db, room_id=run.room_id)
    await engine.reconcile_run(run.id, db)
    await db.refresh(run)
    return run


AGENT = {"type": "agent", "role": "dev"}


def linear_spec() -> dict:
    return {
        "input_schema": {"type": "object", "properties": {"brief": {"type": "string"}}},
        "roles": {"dev": {}},
        "nodes": [
            {**AGENT, "key": "plan", "prompt": "Plan {{input.brief}}",
             "output_schema": {"type": "object", "required": ["steps"],
                               "properties": {"steps": {"type": "array", "items": {"type": "string"}}}}},
            {"key": "ok", "type": "approval", "depends_on": ["plan"],
             "prompt": "Go with {{nodes.plan.output.steps}}?"},
            {**AGENT, "key": "build", "depends_on": ["ok"], "prompt": "Build {{nodes.plan.output.steps}}"},
        ],
    }


async def test_linear_run_with_approval(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, linear_spec())
    run, created = await engine.create_run(pdef, db, run_input={"brief": "a site"},
                                           trigger_type="manual", created_by=user_id)
    assert created and run.status == RUN_RUNNING
    tasks = await _tasks(db, run)
    assert {t.pipeline_node_key for t in tasks} == {"plan", "ok", "build"}
    plan, ok, build = _by(tasks, "plan"), _by(tasks, "ok"), _by(tasks, "build")
    assert plan.id in dispatched and plan.origin == "pipeline"
    assert plan.output_schema["required"] == ["steps"]
    assert "a site" in plan.description and "[input.brief]" in plan.description
    assert ok.checkpoint_kind == "confirm" and ok.dispatch_status == DispatchStatus.BLOCKED
    assert build.assigned_agent_id == agent_id and build.pipeline_rendered_at is None

    await _finish_task(db, plan, output={"steps": ["html", "css"]})
    await db.refresh(ok)
    assert ok.pipeline_rendered_at is not None
    assert '"css"' in ok.checkpoint_payload["prompt"]
    run = await _tick(db, run)
    assert run.status == RUN_RUNNING and run.state["waiting_human"] is True

    await _finish_task(db, ok)  # the human approved
    await db.refresh(build)
    assert build.id in dispatched
    assert '"html"' in build.description
    run = await _tick(db, run)
    assert run.state["waiting_human"] is False

    await _finish_task(db, build)
    run = await _tick(db, run)
    assert run.status == RUN_SUCCEEDED and run.finished_at is not None


def group_spec(for_each: str) -> dict:
    return {
        "input_schema": {"type": "object",
                         "properties": {"topics": {"type": "array", "items": {"type": "string"}}}},
        "roles": {"dev": {}},
        "nodes": [
            {**AGENT, "key": "outline", "prompt": "Outline",
             "output_schema": {"type": "object",
                               "properties": {"topics": {"type": "array", "items": {"type": "string"}}}}},
            {"key": "article", "type": "group", "for_each": for_each, "depends_on": ["outline"],
             "max_items": 3,
             "nodes": [
                 {**AGENT, "key": "write", "prompt": "Write {{item}} #{{item_index}}",
                  "output_schema": {"type": "object", "properties": {"slug": {"type": "string"}}}},
                 {**AGENT, "key": "check", "depends_on": ["write"], "prompt": "Check {{nodes.write.output.slug}}",
                  "output_schema": {"type": "object", "properties": {"slug": {"type": "string"}}}},
             ]},
            {**AGENT, "key": "publish", "depends_on": ["article"],
             "prompt": "Publish {{nodes.article[*].output.slug}}"},
        ],
    }


async def test_group_from_input_expands_at_start(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, group_spec("input.topics"))
    run, _ = await engine.create_run(pdef, db, run_input={"topics": ["x", "y"]}, trigger_type="manual")
    tasks = await _tasks(db, run)
    assert len(tasks) == 1 + 2 * 2 + 1
    w0, c0, w1 = _by(tasks, "write", 0), _by(tasks, "check", 0), _by(tasks, "write", 1)
    # The group waits for outline (its depends_on); inside a copy check waits for write.
    assert w0.dispatch_status == DispatchStatus.BLOCKED
    await _finish_task(db, _by(tasks, "outline"), output={"topics": []})
    await db.refresh(w0)
    await db.refresh(w1)
    assert w0.id in dispatched and w1.id in dispatched
    assert "[item]" in w0.description and "x" in w0.description
    await db.refresh(c0)
    assert c0.dispatch_status == DispatchStatus.BLOCKED
    await _finish_task(db, w0, output={"slug": "post-x"})
    await db.refresh(c0)
    assert "post-x" in c0.description
    for t in (c0, w1, _by(tasks, "check", 1)):
        await db.refresh(t)
        await _finish_task(db, t, output={"slug": f"s-{t.pipeline_node_key}-{t.pipeline_item_index}"})
    publish = _by(await _tasks(db, run), "publish")
    assert publish.id in dispatched
    assert "s-check-0" in publish.description and "s-check-1" in publish.description
    await _finish_task(db, publish)
    run = await _tick(db, run)
    assert run.status == RUN_SUCCEEDED


async def test_group_from_output_waits_for_the_source(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, group_spec("nodes.outline.output.topics"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    tasks = await _tasks(db, run)
    # Only outline exists: the group needs its output, publish needs the group.
    assert [t.pipeline_node_key for t in tasks] == ["outline"]
    assert run.state["nodes"]["article"]["status"] == engine.NODE_PENDING
    await _finish_task(db, tasks[0], output={"topics": ["a", "b", "c"]})
    run = await _tick(db, run)
    tasks = await _tasks(db, run)
    assert len(tasks) == 1 + 3 * 2 + 1
    assert run.state["nodes"]["article"] == {"status": "materialized", "items": 3}
    assert _by(tasks, "write", 2).id in dispatched
    assert _by(tasks, "publish").dispatch_status == DispatchStatus.BLOCKED


async def test_empty_group_is_not_an_error(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, group_spec("nodes.outline.output.topics"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    await _finish_task(db, (await _tasks(db, run))[0], output={"topics": []})
    run = await _tick(db, run)
    assert run.state["nodes"]["article"]["status"] == engine.NODE_EMPTY
    publish = _by(await _tasks(db, run), "publish")
    assert publish.id in dispatched  # waits on outline only, which is done
    await _finish_task(db, publish)
    run = await _tick(db, run)
    assert run.status == RUN_SUCCEEDED


async def test_too_many_items_fails_the_group(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, group_spec("nodes.outline.output.topics"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    await _finish_task(db, (await _tasks(db, run))[0], output={"topics": list("abcd")})
    run = await _tick(db, run)
    assert run.state["nodes"]["article"]["status"] == engine.NODE_FAILED
    assert run.state["nodes"]["publish"]["status"] == engine.NODE_SKIPPED
    assert run.status == RUN_PARTIAL  # outline succeeded


def diamond_spec(join: str) -> dict:
    return {
        "roles": {"dev": {}},
        "nodes": [
            {**AGENT, "key": "a", "prompt": "a"},
            {**AGENT, "key": "b", "prompt": "b"},
            {**AGENT, "key": "c", "prompt": "c", "depends_on": ["a", "b"], "join": join},
        ],
    }


async def test_join_all_failure_makes_the_run_partial(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, diamond_spec("all"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    tasks = await _tasks(db, run)
    await _finish_task(db, _by(tasks, "a"), state=TaskState.FAILED, stop_reason="provider_error")
    await _finish_task(db, _by(tasks, "b"))
    run = await _tick(db, run)
    c = _by(await _tasks(db, run), "c")
    assert c.state == TaskState.SKIPPED
    assert run.status == RUN_PARTIAL


async def test_join_any_success_runs_after_one_success(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, diamond_spec("any_success"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    tasks = await _tasks(db, run)
    assert {t.pipeline_node_key for t in tasks} == {"a", "b"}  # c waits for both to settle
    await _finish_task(db, _by(tasks, "a"), state=TaskState.FAILED, stop_reason="provider_error")
    run = await _tick(db, run)
    assert {t.pipeline_node_key for t in await _tasks(db, run)} == {"a", "b"}
    await _finish_task(db, _by(tasks, "b"))
    run = await _tick(db, run)
    c = _by(await _tasks(db, run), "c")
    assert c.id in dispatched
    await _finish_task(db, c)
    run = await _tick(db, run)
    assert run.status == RUN_PARTIAL


async def test_any_success_with_no_success_is_skipped(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, diamond_spec("any_success"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    tasks = await _tasks(db, run)
    for key in ("a", "b"):
        await _finish_task(db, _by(tasks, key), state=TaskState.CANCELLED)
    run = await _tick(db, run)
    assert run.state["nodes"]["c"]["status"] == engine.NODE_SKIPPED
    assert run.status == RUN_FAILED


async def test_node_retries_restart_a_failed_node(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {"roles": {"dev": {}}, "nodes": [{**AGENT, "key": "a", "prompt": "a", "retries": 1}]}
    pdef = await _pipeline(db, room_id, agent_id, spec)
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    a = _by(await _tasks(db, run), "a")
    await _finish_task(db, a, state=TaskState.FAILED, stop_reason="output_invalid")
    run = await _tick(db, run)
    await db.refresh(a)
    assert a.retry_count == 1 and a.state == TaskState.IN_PROGRESS  # restarted and re-dispatched
    assert run.status == RUN_RUNNING
    await _finish_task(db, a, state=TaskState.FAILED, stop_reason="output_invalid")
    run = await _tick(db, run)
    assert run.status == RUN_FAILED  # the one retry is spent


async def test_inputs_over_the_limit_fail_the_node(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {
        "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
        "roles": {"dev": {}},
        "settings": {"inputs_token_limit": 1000},
        "nodes": [{**AGENT, "key": "a", "prompt": "Summarise {{input.text}}"}],
    }
    pdef = await _pipeline(db, room_id, agent_id, spec)
    run, _ = await engine.create_run(pdef, db, run_input={"text": "w " * 10_000}, trigger_type="manual")
    a = _by(await _tasks(db, run), "a")
    assert a.state == TaskState.FAILED and a.stop_reason == "inputs_too_large"
    assert a.id not in dispatched
    run = await _tick(db, run)
    assert run.status == RUN_FAILED


async def test_room_queue_one_run_at_a_time(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {"roles": {"dev": {}}, "nodes": [{**AGENT, "key": "a", "prompt": "a"}]}
    pdef = await _pipeline(db, room_id, agent_id, spec)
    other = await _pipeline(db, room_id, agent_id, spec, name="q")
    first, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    second, _ = await engine.create_run(other, db, run_input={}, trigger_type="manual")
    assert first.status == RUN_RUNNING and second.status == RUN_QUEUED
    assert await _tasks(db, second) == []
    await _finish_task(db, _by(await _tasks(db, first), "a"))
    await _tick(db, first)
    await db.refresh(second)
    assert first.status == RUN_SUCCEEDED and second.status == RUN_RUNNING
    assert len(await _tasks(db, second)) == 1


async def test_run_waiting_on_a_person_releases_the_queue_when_allowed(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {"roles": {"dev": {}}, "settings": {"release_queue_while_waiting": True},
            "nodes": [{"key": "ok", "type": "approval", "prompt": "Go?"}]}
    pdef = await _pipeline(db, room_id, agent_id, spec)
    plain = await _pipeline(db, room_id, agent_id,
                            {"roles": {"dev": {}}, "nodes": [{**AGENT, "key": "a", "prompt": "a"}]}, name="q")
    first, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    second, _ = await engine.create_run(plain, db, run_input={}, trigger_type="manual")
    # The approval was published at once; the run waits on a person and lets go.
    await db.refresh(first)
    await db.refresh(second)
    assert first.status == RUN_RUNNING and first.state["waiting_human"] is True
    assert second.status == RUN_RUNNING


async def test_run_waiting_on_a_person_holds_the_queue_by_default(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {"roles": {"dev": {}}, "nodes": [{"key": "ok", "type": "approval", "prompt": "Go?"}]}
    pdef = await _pipeline(db, room_id, agent_id, spec)
    first, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    second, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    await db.refresh(first)
    await db.refresh(second)
    assert first.state["waiting_human"] is True and second.status == RUN_QUEUED


async def test_reconcile_after_restart_picks_runs_up(db, dispatched):
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import sessionmaker

    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, group_spec("nodes.outline.output.topics"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    outline = (await _tasks(db, run))[0]
    # The node finished while the Hub was down: no hook ran.
    outline.state = TaskState.COMPLETED
    outline.output = {"topics": ["a"]}
    db.add(outline)
    await db.commit()
    # A second run of the room queued meanwhile.
    queued = PipelineRun(def_id=pdef.id, version_id=run.version_id, room_id=room_id,
                         status=RUN_QUEUED, input={}, state={"roles": run.state["roles"], "nodes": {}})
    db.add(queued)
    await db.commit()

    factory = sessionmaker(db.bind, class_=AsyncSession, expire_on_commit=False)
    async with factory() as fresh:
        await engine.reconcile_pipeline_runs(fresh)
    await db.refresh(run)
    tasks = await _tasks(db, run)
    assert run.state["nodes"]["article"]["status"] == "materialized"
    assert len(tasks) == 1 + 2 + 1
    await db.refresh(queued)
    assert queued.status == RUN_QUEUED  # the first run still holds the room


async def test_cancel_run(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, group_spec("nodes.outline.output.topics"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    queued, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    run = await engine.cancel_run(run, db)
    assert run.status == RUN_CANCELLED
    outline = (await _tasks(db, run))[0]
    assert outline.state == TaskState.CANCELLED and outline.stop_reason == "pipeline_cancelled"
    assert run.state["nodes"]["article"]["status"] == engine.NODE_CANCELLED
    await db.refresh(queued)
    assert queued.status == RUN_RUNNING


async def test_cancel_queued_run(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {"roles": {"dev": {}}, "nodes": [{**AGENT, "key": "a", "prompt": "a"}]}
    pdef = await _pipeline(db, room_id, agent_id, spec)
    await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    queued, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    queued = await engine.cancel_run(queued, db)
    assert queued.status == RUN_CANCELLED and await _tasks(db, queued) == []


async def test_run_timeout_fails_the_run(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {"roles": {"dev": {}}, "settings": {"run_timeout_min": 5},
            "nodes": [{**AGENT, "key": "a", "prompt": "a"}]}
    pdef = await _pipeline(db, room_id, agent_id, spec)
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    run.started_at = datetime.now(timezone.utc) - timedelta(minutes=6)
    db.add(run)
    await db.commit()
    run = await _tick(db, run)
    assert run.status == RUN_FAILED and "timeout" in (run.error or "")
    a = _by(await _tasks(db, run), "a")
    assert a.state == TaskState.CANCELLED and a.stop_reason == "run_timeout"


async def test_time_waiting_on_a_person_does_not_count(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {"roles": {"dev": {}}, "settings": {"run_timeout_min": 5},
            "nodes": [{"key": "ok", "type": "approval", "prompt": "Go?"}]}
    pdef = await _pipeline(db, room_id, agent_id, spec)
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    await db.refresh(run)
    long_ago = datetime.now(timezone.utc) - timedelta(hours=3)
    run.started_at = long_ago
    run.state = {**run.state, "waiting_since": long_ago.isoformat()}
    db.add(run)
    await db.commit()
    run = await _tick(db, run)
    assert run.status == RUN_RUNNING


async def test_approval_timeout_continue(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {"roles": {"dev": {}}, "nodes": [
        {"key": "ok", "type": "approval", "prompt": "Go?", "timeout_min": 10, "on_timeout": "continue"},
        {**AGENT, "key": "a", "prompt": "a", "depends_on": ["ok"]}]}
    pdef = await _pipeline(db, room_id, agent_id, spec)
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    ok = _by(await _tasks(db, run), "ok")
    await db.refresh(run)
    run.state = {**run.state, "approvals": {str(ok.id): {
        "since": (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat()}}}
    db.add(run)
    await db.commit()
    run = await _tick(db, run)
    await db.refresh(ok)
    assert ok.state == TaskState.COMPLETED and ok.checkpoint_choice["by"] == "timeout"
    assert _by(await _tasks(db, run), "a").id in dispatched


async def test_bad_input_and_unbound_role_are_refused(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, linear_spec())
    with pytest.raises(engine.RunInputError) as exc:
        await engine.create_run(pdef, db, run_input={"brief": 5}, trigger_type="manual")
    assert any(e.startswith("input.brief:") for e in exc.value.errors)
    role = await db.get(PipelineRole, (pdef.id, "dev"))
    role.agent_id = None
    db.add(role)
    await db.commit()
    with pytest.raises(engine.RunInputError) as exc:
        await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    assert exc.value.errors == ["roles.dev: no agent is assigned to this role"]


async def test_idempotency_key_returns_the_same_run(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, linear_spec())
    first, created = await engine.create_run(pdef, db, run_input={}, trigger_type="cron",
                                             idempotency_key="t1@2026-12-05T10:00")
    again, created_again = await engine.create_run(pdef, db, run_input={}, trigger_type="cron",
                                                   idempotency_key="t1@2026-12-05T10:00")
    assert created and not created_again and again.id == first.id


async def test_quota_stop_fails_the_run(db, dispatched, monkeypatch):
    from app.core import work_gates

    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, linear_spec())
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")

    async def refused(room_id, db):
        return work_gates.WorkRefusal(text="hours are spent", event_type="X", reason="hours")

    monkeypatch.setattr(work_gates, "work_refusal", refused)
    run = await _tick(db, run)
    assert run.status == RUN_FAILED and "quota" in run.error
    plan = _by(await _tasks(db, run), "plan")
    assert plan.state == TaskState.FAILED and plan.stop_reason == "quota"


# ---------------------------------------------------------------------------
# Conditions (internal design notes E1)
# ---------------------------------------------------------------------------

CHECK_SCHEMA = {"type": "object", "required": ["ok", "problems"],
                "properties": {"ok": {"type": "boolean"},
                               "problems": {"type": "array", "items": {"type": "string"}}}}


def branch_spec(join: str | None = None) -> dict:
    nodes = [
        {**AGENT, "key": "check", "prompt": "Check the server", "output_schema": CHECK_SCHEMA},
        {**AGENT, "key": "notify", "depends_on": ["check"], "when": "nodes.check.output.ok",
         "prompt": "Notify: the server is up",
         "output_schema": {"type": "object", "properties": {"sent": {"type": "boolean"}}}},
        {**AGENT, "key": "repair", "when": "not nodes.check.output.ok",
         "prompt": "Fix {{ nodes.check.output.problems }}",
         "output_schema": {"type": "object", "properties": {"fixed": {"type": "boolean"}}}},
    ]
    if join is not None:
        nodes.append({**AGENT, "key": "final", "depends_on": ["notify", "repair"], "join": join,
                      "prompt": "Sum up {{ nodes.repair.output }} and {{ nodes.notify.output }}"})
    return {"roles": {"dev": {}}, "nodes": nodes}


async def test_when_takes_one_of_two_branches(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, branch_spec())
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    # Both conditional nodes wait for check's output: no tasks yet.
    assert [t.pipeline_node_key for t in await _tasks(db, run)] == ["check"]
    assert run.state["nodes"]["repair"]["status"] == engine.NODE_PENDING

    await _finish_task(db, _by(await _tasks(db, run), "check"), output={"ok": True, "problems": []})
    run = await _tick(db, run)
    tasks = await _tasks(db, run)
    assert {t.pipeline_node_key for t in tasks} == {"check", "notify"}
    assert run.state["nodes"]["repair"]["status"] == engine.NODE_NOT_TAKEN
    notify = _by(tasks, "notify")
    assert notify.id in dispatched
    await _finish_task(db, notify, output={"sent": True})
    run = await _tick(db, run)
    assert run.status == RUN_SUCCEEDED  # a not-taken branch is not a partial run
    report = run.report
    assert report["counts"].get("not_taken") == 1 and report["failures"] == []
    from app.core.pipelines.report import finished_text

    assert "2/3 nodes done · 1 not taken" in finished_text(report)


async def test_when_other_branch_and_join_all(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, branch_spec("all"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    await _finish_task(db, _by(await _tasks(db, run), "check"),
                       output={"ok": False, "problems": ["disk full"]})
    run = await _tick(db, run)
    tasks = await _tasks(db, run)
    assert run.state["nodes"]["notify"]["status"] == engine.NODE_NOT_TAKEN
    repair = _by(tasks, "repair")
    assert repair.id in dispatched and "disk full" in repair.description
    final = _by(tasks, "final")  # a not-taken dependency does not hold `all` back
    assert final.dispatch_status == DispatchStatus.BLOCKED
    await _finish_task(db, repair, output={"fixed": True})
    await db.refresh(final)
    assert final.id in dispatched
    assert "node notify was not taken" in final.description
    assert '"fixed": true' in final.description
    await _finish_task(db, final)
    run = await _tick(db, run)
    assert run.status == RUN_SUCCEEDED


async def test_not_taken_deps_over_one_task_make_one_edge(db, dispatched):
    """Two not-taken deps resolve to their shared upstream: one edge, not three.

    Prod 2026-12-21: scan depended on account, prepare and cleanup_orders, the
    last two on account and not taken; every reconcile inserted the same
    task_dependency row three times and the run never moved past account.
    """
    from sqlalchemy import select

    from app.models.task import TaskDependency

    flag = {"type": "object", "properties": {"setup": {"type": "boolean"},
                                             "cleanup": {"type": "boolean"}}}
    spec = {"roles": {"dev": {}}, "nodes": [
        {**AGENT, "key": "account", "prompt": "Read the account", "output_schema": flag},
        {**AGENT, "key": "prepare", "depends_on": ["account"],
         "when": "nodes.account.output.setup", "prompt": "Prepare"},
        {**AGENT, "key": "cleanup", "depends_on": ["account"],
         "when": "nodes.account.output.cleanup", "prompt": "Clean up"},
        {**AGENT, "key": "scan", "depends_on": ["account", "prepare", "cleanup"],
         "prompt": "Scan"},
    ]}
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, spec)
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    account = _by(await _tasks(db, run), "account")
    await _finish_task(db, account, output={"setup": False, "cleanup": False})
    run = await _tick(db, run)
    assert run.state["nodes"]["prepare"]["status"] == engine.NODE_NOT_TAKEN
    assert run.state["nodes"]["cleanup"]["status"] == engine.NODE_NOT_TAKEN
    scan = _by(await _tasks(db, run), "scan")
    edges = (await db.execute(
        select(TaskDependency.depends_on_id).where(TaskDependency.task_id == scan.id)
    )).scalars().all()
    assert edges == [account.id]
    assert scan.id in dispatched
    run = await _tick(db, run)  # a later reconcile adds nothing and does not fail
    assert [t.pipeline_node_key for t in await _tasks(db, run)].count("scan") == 1


async def test_when_join_any_success_ignores_not_taken(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, branch_spec("any_success"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    await _finish_task(db, _by(await _tasks(db, run), "check"), output={"ok": True, "problems": []})
    run = await _tick(db, run)
    # repair is not taken; notify failing leaves no success: final is skipped,
    # check's success does not count through the not-taken branch.
    await _finish_task(db, _by(await _tasks(db, run), "notify"), state=TaskState.FAILED,
                       stop_reason="provider_error")
    run = await _tick(db, run)
    assert run.state["nodes"]["final"]["status"] == engine.NODE_SKIPPED
    assert run.status == RUN_PARTIAL


async def test_when_join_any_success_runs_after_the_taken_branch(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, branch_spec("any_success"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    await _finish_task(db, _by(await _tasks(db, run), "check"), output={"ok": True, "problems": []})
    run = await _tick(db, run)
    await _finish_task(db, _by(await _tasks(db, run), "notify"), output={"sent": True})
    run = await _tick(db, run)
    final = _by(await _tasks(db, run), "final")
    assert final.id in dispatched and "node repair was not taken" in final.description
    await _finish_task(db, final)
    run = await _tick(db, run)
    assert run.status == RUN_SUCCEEDED


async def test_when_every_any_success_dependency_not_taken(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {
        "input_schema": {"type": "object", "properties": {"mode": {"type": "string"}}},
        "roles": {"dev": {}},
        "nodes": [
            {**AGENT, "key": "a", "prompt": "a", "when": 'input.mode == "a"'},
            {**AGENT, "key": "b", "prompt": "b", "when": 'input.mode == "b"'},
            {**AGENT, "key": "c", "prompt": "c", "depends_on": ["a", "b"], "join": "any_success"},
        ],
    }
    pdef = await _pipeline(db, room_id, agent_id, spec)
    run, _ = await engine.create_run(pdef, db, run_input={"mode": "none"}, trigger_type="manual")
    assert run.state["nodes"]["a"]["status"] == engine.NODE_NOT_TAKEN
    assert run.state["nodes"]["b"]["status"] == engine.NODE_NOT_TAKEN
    c = _by(await _tasks(db, run), "c")
    assert c.id in dispatched
    await _finish_task(db, c)
    run = await _tick(db, run)
    assert run.status == RUN_SUCCEEDED


async def test_when_source_failed_skips_the_node(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, branch_spec())
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    await _finish_task(db, _by(await _tasks(db, run), "check"), state=TaskState.FAILED,
                       stop_reason="provider_error")
    run = await _tick(db, run)
    assert run.state["nodes"]["notify"]["status"] == engine.NODE_SKIPPED
    assert run.state["nodes"]["repair"]["status"] == engine.NODE_SKIPPED
    assert run.status == RUN_FAILED


async def test_when_in_a_group_per_copy(db, dispatched):
    room_id, user_id, agent_id = await _room(db)
    spec = {
        "input_schema": {"type": "object", "properties": {"hosts": {"type": "array", "items": {
            "type": "object", "properties": {"name": {"type": "string"},
                                             "down": {"type": "boolean"}}}}}},
        "roles": {"dev": {}},
        "nodes": [
            {"key": "per_host", "type": "group", "for_each": "input.hosts", "nodes": [
                {**AGENT, "key": "fix", "when": "item.down", "prompt": "Fix {{ item.name }}",
                 "output_schema": {"type": "object", "properties": {"done": {"type": "boolean"}}}},
                {**AGENT, "key": "note", "depends_on": ["fix"], "prompt": "Note {{ nodes.fix.output }}",
                 "output_schema": {"type": "object", "properties": {"text": {"type": "string"}}}},
            ]},
        ],
    }
    pdef = await _pipeline(db, room_id, agent_id, spec)
    run, _ = await engine.create_run(
        pdef, db, run_input={"hosts": [{"name": "a", "down": True}, {"name": "b", "down": False}]},
        trigger_type="manual",
    )
    tasks = await _tasks(db, run)
    fix0, fix1 = _by(tasks, "fix", 0), _by(tasks, "fix", 1)
    assert fix0.id in dispatched
    # Copy 1: fix is closed without work, its note goes on with a null input.
    assert fix1.id not in dispatched
    assert fix1.state == TaskState.COMPLETED and fix1.stop_reason == engine.STOP_REASON_NOT_TAKEN
    assert fix1.output is None
    note1 = _by(tasks, "note", 1)
    await db.refresh(note1)
    assert note1.id in dispatched and "node fix was not taken" in note1.description
    await _finish_task(db, fix0, output={"done": True})
    note0 = _by(await _tasks(db, run), "note", 0)
    assert note0.id in dispatched and '"done": true' in note0.description
    for t in (note0, note1):
        await db.refresh(t)
        await _finish_task(db, t, output={"text": "ok"})
    run = await _tick(db, run)
    assert run.status == RUN_SUCCEEDED
    rows = {(r["key"], r["item"]): r for r in run.report["nodes"]}
    assert rows[("fix", 1)]["status"] == "not_taken" and rows[("fix", 0)]["status"] == "completed"
    assert run.report["failures"] == []
