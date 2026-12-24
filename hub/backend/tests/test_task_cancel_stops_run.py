"""Cancelling a task from an agent session must stop the agent working on it.

ChatMaster's ``task_update(state="cancelled")`` used to change only the task's
state. The executor kept deploying for another 48 minutes next to the
replacement task on the same host, then moved the cancelled task to
waiting_review from the stale copy in its own DB session.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest
import pytest_asyncio

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="needs PostgreSQL"),
]


@pytest_asyncio.fixture
async def factory():
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker
    from sqlmodel import SQLModel

    import app.models  # noqa: F401

    url = os.environ["DATABASE_URL"].replace("postgresql://", "postgresql+asyncpg://")
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    yield sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def _running_task(factory) -> dict:
    """A task in progress with an open proxy pair and an open ChatMaster dialogue."""
    from app.models.goal import RoomGoal
    from app.models.session import CmAgentProxySession, UserCmSession
    from app.models.task import DispatchStatus, Task, TaskState
    from tests.test_session_close import _insert_fixtures

    room_id, user_id, agent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ids = {"room": room_id, "agent": agent_id, "run": str(uuid.uuid4())}
    async with factory() as db:
        await _insert_fixtures(db, room_id, user_id, agent_id)
        goal = RoomGoal(room_id=room_id, title="g")
        db.add(goal)
        await db.flush()
        task = Task(
            room_id=room_id, title="deploy", goal_id=goal.id, assigned_agent_id=agent_id,
            state=TaskState.IN_PROGRESS, dispatch_status=DispatchStatus.DISPATCHED,
            run_id=ids["run"], runtime_state="running",
        )
        db.add(task)
        await db.flush()
        proxy = CmAgentProxySession(
            room_id=room_id, kind="cm_agent_proxy", side="agent",
            task_id=task.id, goal_id=goal.id, agent_id=agent_id,
        )
        cm = UserCmSession(
            room_id=room_id, kind="user_cm_p1", user_id=user_id,
            chat_master_agent_id=agent_id, goal_id=goal.id,
        )
        db.add_all([proxy, cm])
        await db.commit()
        ids |= {"task": task.id, "proxy": proxy.id, "cm": cm.id}
    return ids


def _ctx(db, ids, *, session, task_id=None, run_id=None):
    from app.core.tools.registry import ToolContext

    return ToolContext(
        room_id=ids["room"], session_id=session, task_id=task_id, db=db, run_id=run_id,
    )


async def _assert_stopped(factory, ids):
    from app.core.task_runtime import is_run_current
    from app.models.session.base import Session
    from app.models.task import Task, TaskState

    async with factory() as db:
        task = await db.get(Task, ids["task"])
        assert task.state == TaskState.CANCELLED
        assert not await is_run_current(ids["task"], ids["run"], db)
        assert (await db.get(Session, ids["proxy"])).closed_at is not None


@pytest.mark.asyncio
async def test_chatmaster_cancel_stops_the_agent_and_stays_cancelled(factory):
    from app.core.task_runtime import register_local_proxy_task
    from app.core.tools._task_update import TaskUpdateTool
    from app.models.session.base import Session
    from app.models.task import Task

    ids = await _running_task(factory)
    loop_task = asyncio.create_task(asyncio.sleep(60))
    register_local_proxy_task(ids["task"], loop_task)

    async with factory() as agent_db:
        # The executor's DB session holds the task as it was at the start.
        cached = await agent_db.get(Task, ids["task"])
        assert cached.state.value == "in_progress"
        await agent_db.commit()

        async with factory() as db:
            result = json.loads(await TaskUpdateTool().execute(
                _ctx(db, ids, session=ids["cm"]),
                {"task_id": str(ids["task"]), "state": "cancelled"},
            ))
        assert result["execution_stopped"] is True
        assert "not rolled back" in result["note"]

        await asyncio.wait([loop_task], timeout=2)
        assert loop_task.cancelled()
        await _assert_stopped(factory, ids)

        # A late report from the executor cannot bring the task back.
        late = await TaskUpdateTool().execute(
            _ctx(agent_db, ids, session=ids["proxy"], task_id=ids["task"], run_id=ids["run"]),
            {"task_id": str(ids["task"]), "state": "waiting_review"},
        )
        assert late.startswith("Error: invalid state transition 'cancelled'")
        await agent_db.commit()

    await _assert_stopped(factory, ids)
    async with factory() as db:
        assert (await db.get(Session, ids["cm"])).closed_at is None


@pytest.mark.asyncio
async def test_agent_cancelling_its_own_task_is_not_interrupted_mid_call(factory):
    from app.core.task_runtime import register_local_proxy_task
    from app.core.tools._task_update import TaskUpdateTool

    ids = await _running_task(factory)

    async def run():
        async with factory() as db:
            result = await TaskUpdateTool().execute(
                _ctx(db, ids, session=ids["proxy"], task_id=ids["task"], run_id=ids["run"]),
                {"task_id": str(ids["task"]), "state": "cancelled"},
            )
            await asyncio.sleep(0)
            return json.loads(result)

    loop_task = asyncio.create_task(run())
    register_local_proxy_task(ids["task"], loop_task)
    assert (await loop_task)["state"] == "cancelled"
    await _assert_stopped(factory, ids)


@pytest.mark.asyncio
async def test_tasks_cancel_close_action_stops_the_agent(factory):
    from app.core.session_close import SessionCloseActions, apply_close_actions
    from app.models.session import UserCmSession

    ids = await _running_task(factory)
    async with factory() as db:
        session = await db.get(UserCmSession, ids["cm"])
        await apply_close_actions(session, SessionCloseActions(tasks_cancel=[ids["task"]]), db)
        await db.commit()
    await _assert_stopped(factory, ids)
