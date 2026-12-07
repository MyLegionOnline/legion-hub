"""FAILED / SKIPPED cascade over task dependencies (internal design notes E0).

A task whose predecessor failed, was cancelled or rejected used to stay
dispatch-blocked forever. ``reconcile_dependency_skips`` now moves it to
SKIPPED (the whole tail of the chain), and back to the state it waited in once
the predecessor is retried.

Unit tests need no database. DB tests need a fresh PostgreSQL database (the
``taskstate`` enum must already carry FAILED/SKIPPED):

    DATABASE_URL=postgresql+asyncpg://.../legion_task_skip_test \
        pytest tests/test_task_dependency_skips.py
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import AsyncGenerator

import pytest
import pytest_asyncio

from app.core.task_deps import (
    create_tasks_with_deps,
    reconcile_dependency_skips,
    try_unblock_tasks,
)
from app.models.task import (
    STOP_REASON_DEPENDENCY_FAILED,
    TASK_FAILED_STATES,
    TASK_TRANSITIONS,
    DispatchStatus,
    Task,
    TaskState,
)


# ---------------------------------------------------------------------------
# Unit — the state machine
# ---------------------------------------------------------------------------


class TestStateMachine:
    def test_run_states_can_fail(self):
        for state in (TaskState.ASSIGNED, TaskState.IN_PROGRESS, TaskState.PAUSING, TaskState.RESUMING):
            assert TaskState.FAILED in TASK_TRANSITIONS[state]

    def test_failed_is_retryable_and_cancellable(self):
        allowed = TASK_TRANSITIONS[TaskState.FAILED]
        assert TaskState.ASSIGNED in allowed
        assert TaskState.CANCELLED in allowed

    def test_skipped_returns_to_waiting_states_or_cancels(self):
        allowed = set(TASK_TRANSITIONS[TaskState.SKIPPED])
        assert allowed == {
            TaskState.DRAFT, TaskState.WAITING_APPROVAL, TaskState.APPROVED,
            TaskState.ASSIGNED, TaskState.CANCELLED,
        }

    def test_failed_states(self):
        assert {TaskState.FAILED, TaskState.SKIPPED} <= TASK_FAILED_STATES

    def test_board_snapshot_reason_for_failed_and_skipped(self):
        from app.core.board_snapshot import _blocked_reason

        failed = Task(room_id=uuid.uuid4(), title="x", state=TaskState.FAILED, stop_reason="timeout")
        assert _blocked_reason(failed) == "Failed (timeout) — Retry"
        failed.auto_retry_at = datetime.now(timezone.utc)
        assert "automatic retry" in _blocked_reason(failed)
        skipped = Task(room_id=uuid.uuid4(), title="y", state=TaskState.SKIPPED)
        assert _blocked_reason(skipped).startswith("Skipped")


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------

DB_URL = os.environ.get("DATABASE_URL", "")
pytestmark_db = pytest.mark.skipif(not DB_URL, reason="DATABASE_URL not set")


@pytest_asyncio.fixture
async def db() -> AsyncGenerator:
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker
    from sqlmodel import SQLModel

    import app.models  # noqa: F401 — register every table

    engine = create_async_engine(DB_URL, echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


async def _room(db) -> tuple[uuid.UUID, uuid.UUID]:
    from sqlalchemy import text

    room_id, user_id, agent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await db.execute(
        text(
            'INSERT INTO "user" (id, email, hashed_password, is_active, two_factor_enabled) '
            "VALUES (:id, :email, 'x', true, false)"
        ),
        {"id": str(user_id), "email": f"{user_id}@test.com"},
    )
    await db.execute(
        text(
            "INSERT INTO room (id, name, type, room_type, has_coordinator, creator_id, state) "
            "VALUES (:id, 'test', 'group', 'group', false, :cid, 'PLANNING')"
        ),
        {"id": str(room_id), "cid": str(user_id)},
    )
    await db.execute(
        text(
            "INSERT INTO agent (id, nickname, agent_uid, agent_type, status, version, "
            "update_policy, short_description, owner_id, token) "
            "VALUES (:id, 'a', :uid, 'internal', 'offline', '1', 'manual', '', :oid, :tok)"
        ),
        {"id": str(agent_id), "uid": f"t-{agent_id}", "oid": str(user_id), "tok": f"k-{agent_id}"},
    )
    await db.flush()
    return room_id, agent_id


async def _graph(db, spec: list[tuple[str, list[str], TaskState]]) -> dict[str, Task]:
    room_id, agent_id = await _room(db)
    tasks = {
        ref: Task(room_id=room_id, title=ref, state=state, assigned_agent_id=agent_id)
        for ref, _deps, state in spec
    }
    for t in tasks.values():
        db.add(t)
    await create_tasks_with_deps([(ref, deps, tasks[ref]) for ref, deps, _ in spec], db)
    await db.commit()
    return tasks


async def _set(db, task: Task, state: TaskState, **fields) -> None:
    task.state = state
    for key, value in fields.items():
        setattr(task, key, value)
    db.add(task)
    await db.commit()


async def _reload(db, *tasks: Task) -> None:
    for t in tasks:
        await db.refresh(t)


@pytest.mark.db
@pytestmark_db
@pytest.mark.asyncio
class TestDependencySkipsDB:
    async def test_cancelled_predecessor_skips_the_whole_chain(self, db):
        g = await _graph(db, [
            ("a", [], TaskState.IN_PROGRESS),
            ("b", ["a"], TaskState.ASSIGNED),
            ("c", ["b"], TaskState.DRAFT),
        ])
        await _set(db, g["a"], TaskState.CANCELLED)

        skipped, reverted = await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        await db.commit()

        assert {t.id for t in skipped} == {g["b"].id, g["c"].id}
        assert reverted == []
        await _reload(db, g["b"], g["c"])
        assert g["b"].state == TaskState.SKIPPED
        assert g["b"].skipped_from == "assigned"
        assert g["b"].stop_reason == STOP_REASON_DEPENDENCY_FAILED
        assert g["c"].skipped_from == "draft"
        assert g["b"].dispatch_status == DispatchStatus.BLOCKED

    async def test_failed_predecessor_skips_a_diamond(self, db):
        g = await _graph(db, [
            ("a", [], TaskState.IN_PROGRESS),
            ("b", ["a"], TaskState.ASSIGNED),
            ("c", ["a"], TaskState.ASSIGNED),
            ("d", ["b", "c"], TaskState.ASSIGNED),
        ])
        await _set(db, g["a"], TaskState.FAILED)

        skipped, _ = await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        await db.commit()
        assert {t.id for t in skipped} == {g["b"].id, g["c"].id, g["d"].id}

    async def test_failed_with_a_pending_auto_retry_does_not_skip(self, db):
        g = await _graph(db, [
            ("a", [], TaskState.IN_PROGRESS),
            ("b", ["a"], TaskState.ASSIGNED),
        ])
        await _set(db, g["a"], TaskState.FAILED)
        g["a"].auto_retry_at = datetime.now(timezone.utc) + timedelta(minutes=2)
        db.add(g["a"])
        await db.commit()

        skipped, _ = await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        assert skipped == []
        await _reload(db, g["b"])
        assert g["b"].state == TaskState.ASSIGNED

    async def test_blocked_predecessor_does_not_skip(self, db):
        """BLOCKED means waiting on someone — it may still finish."""
        g = await _graph(db, [
            ("a", [], TaskState.IN_PROGRESS),
            ("b", ["a"], TaskState.ASSIGNED),
        ])
        await _set(db, g["a"], TaskState.BLOCKED)
        skipped, _ = await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        assert skipped == []

    async def test_running_dependent_is_not_skipped(self, db):
        g = await _graph(db, [
            ("a", [], TaskState.IN_PROGRESS),
            ("b", ["a"], TaskState.ASSIGNED),
        ])
        await _set(db, g["b"], TaskState.IN_PROGRESS)
        await _set(db, g["a"], TaskState.CANCELLED)
        skipped, _ = await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        assert skipped == []

    async def test_retry_reverts_the_chain_and_keeps_it_waiting(self, db):
        g = await _graph(db, [
            ("a", [], TaskState.IN_PROGRESS),
            ("b", ["a"], TaskState.ASSIGNED),
            ("c", ["b"], TaskState.APPROVED),
        ])
        await _set(db, g["a"], TaskState.FAILED)
        await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        await db.commit()

        await _set(db, g["a"], TaskState.ASSIGNED)  # Retry
        skipped, reverted = await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        await db.commit()

        assert skipped == []
        assert {t.id for t in reverted} == {g["b"].id, g["c"].id}
        await _reload(db, g["b"], g["c"])
        assert g["b"].state == TaskState.ASSIGNED
        assert g["c"].state == TaskState.APPROVED
        assert g["b"].skipped_from is None and g["b"].stop_reason is None
        assert g["b"].dispatch_status == DispatchStatus.BLOCKED
        assert g["c"].dispatch_status == DispatchStatus.BLOCKED

    async def test_failed_predecessor_marked_done_promotes_the_dependent(self, db):
        """Mark Done on a FAILED task: try_unblock ignores the SKIPPED dependent,
        the revert promotes it to READY instead."""
        g = await _graph(db, [
            ("a", [], TaskState.IN_PROGRESS),
            ("b", ["a"], TaskState.ASSIGNED),
        ])
        await _set(db, g["a"], TaskState.FAILED)
        await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        await db.commit()

        await _set(db, g["a"], TaskState.COMPLETED)
        assert await try_unblock_tasks(g["a"].id, db) == []
        _, reverted = await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        await db.commit()

        assert [t.id for t in reverted] == [g["b"].id]
        await _reload(db, g["b"])
        assert g["b"].state == TaskState.ASSIGNED
        assert g["b"].dispatch_status == DispatchStatus.READY

    async def test_skipped_task_with_another_failing_predecessor_stays_skipped(self, db):
        g = await _graph(db, [
            ("a", [], TaskState.IN_PROGRESS),
            ("x", [], TaskState.IN_PROGRESS),
            ("b", ["a", "x"], TaskState.ASSIGNED),
        ])
        await _set(db, g["a"], TaskState.FAILED)
        await _set(db, g["x"], TaskState.CANCELLED)
        await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        await db.commit()

        await _set(db, g["a"], TaskState.ASSIGNED)
        _, reverted = await reconcile_dependency_skips(db, room_id=g["a"].room_id)
        assert reverted == []

    async def test_goal_with_a_skipped_tail_completes(self, db):
        from app.core.goal_progress import _TERMINAL_STATES

        assert TaskState.SKIPPED in _TERMINAL_STATES
