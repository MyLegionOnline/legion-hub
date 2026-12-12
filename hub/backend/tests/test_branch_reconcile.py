"""internal design notes E2 — live divergence reconciliation."""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.core import branch_reconcile as br
from app.models.task import TaskState


def _task(branch, *, state=TaskState.WAITING_REVIEW, divergence_state="reviewed", goal_id=None):
    t = MagicMock()
    t.id = uuid4()
    t.branch_name = branch
    t.state = state
    t.divergence_state = divergence_state
    t.goal_id = goal_id
    return t


def _db(tasks, review_started=None):
    """First execute → the open-divergence tasks; later ones → the
    DIVERGENCE_REVIEW_STARTED timestamp lookup."""
    calls = [0]

    async def execute(_stmt):
        i = calls[0]
        calls[0] += 1
        scalars = MagicMock()
        if i == 0:
            scalars.all.return_value = tasks
        else:
            scalars.first.return_value = review_started
        res = MagicMock()
        res.scalars.return_value = scalars
        return res

    db = AsyncMock()
    db.execute = execute
    db.add = MagicMock()
    return db


def _lister(existing, merged):
    async def _list(_room_id, bases):
        if not bases:
            return [{"name": n} for n in sorted(existing)]
        return [
            {"name": n, "base": b, "merged": n in merged, "ahead": 0 if n in merged else 1, "behind": 1}
            for n, b in bases.items() if n in existing
        ]

    return AsyncMock(side_effect=_list)


async def _run(db, tasks_existing, merged=(), divergence=None, *, light=False, dry_run=False):
    divergence = divergence or {"ok": True, "conflict": True}
    with patch.object(br.wsd, "list_workspace_branches", _lister(tasks_existing, set(merged))), \
         patch.object(br.wsd, "git_divergence_workspace", new_callable=AsyncMock,
                      return_value=divergence) as div, \
         patch("app.core.room_git_flow.resolve_task_base", new_callable=AsyncMock, return_value="dev"), \
         patch.object(br, "emit_event", new_callable=AsyncMock) as emit, \
         patch.object(br, "_complete_goals_inline", new_callable=AsyncMock) as inline, \
         patch.object(br, "_complete_goals_in_background") as bg:
        out = await br.reconcile_divergence(uuid4(), db, light=light, dry_run=dry_run)
    return out, emit, div, inline, bg


@pytest.mark.asyncio
async def test_merged_branch_is_resolved_and_completed():
    goal_id = uuid4()
    t = _task("task/a", goal_id=goal_id)
    out, emit, div, inline, bg = await _run(_db([t]), {"main", "dev", "task/a"}, merged={"task/a"})

    assert out["merged"] == [str(t.id)]
    assert t.divergence_state == "resolved"
    assert t.state == TaskState.COMPLETED
    meta = emit.await_args.kwargs["metadata"]
    assert emit.await_args.kwargs["event_type"] == "DIVERGENCE_RESOLVED"
    assert meta["via"] == "reconciled" and meta["decision"] == "merged"
    div.assert_not_awaited()
    inline.assert_awaited_once()
    assert inline.await_args.args[1] == {goal_id}
    bg.assert_not_called()


@pytest.mark.asyncio
async def test_light_mode_leaves_goal_completion_to_background():
    t = _task("task/a", goal_id=uuid4())
    _out, _emit, _div, inline, bg = await _run(
        _db([t]), {"main", "dev", "task/a"}, merged={"task/a"}, light=True,
    )
    inline.assert_not_awaited()
    bg.assert_called_once()


@pytest.mark.asyncio
async def test_gone_branch_cancels_open_task_keeps_terminal():
    open_t = _task("task/a", state=TaskState.BLOCKED)
    done_t = _task("task/b", state=TaskState.COMPLETED)
    out, *_ = await _run(_db([open_t, done_t]), {"main", "dev"})

    assert set(out["gone"]) == {str(open_t.id), str(done_t.id)}
    assert open_t.state == TaskState.CANCELLED and open_t.divergence_state == "resolved"
    assert done_t.state == TaskState.COMPLETED and done_t.divergence_state == "resolved"


@pytest.mark.asyncio
async def test_clean_merge_tree_clears_the_divergence():
    t = _task("task/a", divergence_state="detected")
    out, emit, div, *_ = await _run(
        _db([t]), {"main", "dev", "task/a"}, divergence={"ok": True, "conflict": False},
    )
    assert out["cleared"] == [str(t.id)]
    assert t.divergence_state is None
    assert t.state == TaskState.WAITING_REVIEW
    assert emit.await_args.kwargs["metadata"]["decision"] == "cleared"


@pytest.mark.asyncio
async def test_real_conflict_stays():
    t = _task("task/a", divergence_state="reviewed")
    out, emit, *_ = await _run(_db([t]), {"main", "dev", "task/a"})
    assert not any(out.values())
    assert t.divergence_state == "reviewed"
    emit.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_reviewing_falls_back_to_detected():
    t = _task("task/a", divergence_state="reviewing")
    old = datetime.utcnow() - timedelta(minutes=30)
    out, *_ = await _run(_db([t], review_started=old), {"main", "dev", "task/a"})
    assert out["unstuck"] == [str(t.id)]
    assert t.divergence_state == "detected"


@pytest.mark.asyncio
async def test_fresh_reviewing_is_left_alone():
    t = _task("task/a", divergence_state="reviewing")
    fresh = datetime.utcnow() - timedelta(minutes=2)
    out, _emit, div, *_ = await _run(_db([t], review_started=fresh), {"main", "dev", "task/a"})
    assert not any(out.values())
    assert t.divergence_state == "reviewing"
    div.assert_not_awaited()


@pytest.mark.asyncio
async def test_running_task_and_silent_workspaced_change_nothing():
    running = _task("task/a", state=TaskState.IN_PROGRESS)
    out, *_ = await _run(_db([running]), {"main", "dev"})
    assert not any(out.values()) and running.divergence_state == "reviewed"

    idle = _task("task/b")
    out, *_ = await _run(_db([idle]), set())  # workspaced gave no branches at all
    assert not any(out.values()) and idle.divergence_state == "reviewed"


@pytest.mark.asyncio
async def test_state_fallback_is_throttled_and_skips_when_locked():
    rid = uuid4()
    with patch.object(br, "reconcile_divergence", new_callable=AsyncMock) as rec:
        await br.reconcile_from_state(rid, AsyncMock())
        await br.reconcile_from_state(rid, AsyncMock())
        assert rec.await_count == 1
        assert rec.await_args.kwargs == {"light": True}

        br._room_last_run[rid] = time.monotonic() - br.STATE_RECONCILE_INTERVAL_S - 1
        lock = br._room_lock(rid)
        await lock.acquire()
        try:
            await br.reconcile_from_state(rid, AsyncMock())
        finally:
            lock.release()
        assert rec.await_count == 1


@pytest.mark.asyncio
async def test_after_change_never_raises():
    with patch.object(br, "reconcile_divergence", new_callable=AsyncMock, side_effect=RuntimeError("x")):
        await br.reconcile_after_git_change(uuid4(), AsyncMock())


# ── dry run (E8: "Repair branches" report only) ─────────────────────────────

@pytest.mark.asyncio
async def test_dry_run_reports_every_outcome_and_writes_nothing():
    merged = _task("task/m", goal_id=uuid4())
    gone = _task("task/g", state=TaskState.BLOCKED)
    clean = _task("task/c", divergence_state="detected")
    stuck = _task("task/s", divergence_state="reviewing")
    old = datetime.utcnow() - timedelta(minutes=30)
    db = _db([merged, gone, clean, stuck], review_started=old)

    out, emit, _div, inline, bg = await _run(
        db, {"main", "dev", "task/m", "task/c", "task/s"}, merged={"task/m"},
        divergence={"ok": True, "conflict": False}, dry_run=True,
    )

    assert out["merged"] == [str(merged.id)]
    assert out["gone"] == [str(gone.id)]
    assert set(out["cleared"]) == {str(clean.id), str(stuck.id)}
    assert out["unstuck"] == [str(stuck.id)]
    assert merged.divergence_state == "reviewed" and merged.state == TaskState.WAITING_REVIEW
    assert gone.divergence_state == "reviewed" and gone.state == TaskState.BLOCKED
    assert clean.divergence_state == "detected"
    assert stuck.divergence_state == "reviewing"
    emit.assert_not_awaited()
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
    inline.assert_not_awaited()
    bg.assert_not_called()
