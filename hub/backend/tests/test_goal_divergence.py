"""internal design notes E3 — divergence review for a goal branch."""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.core import branch_reconcile as br
from app.core import goal_divergence as gd
from app.models.task import Task, TaskState

GOAL = "goal/g1-gitlab-token"


def _goal(**kw):
    base = dict(
        id=uuid4(), title="GitLab token", description="", branch_name=GOAL,
        review_state="waiting_review", divergence_state="reviewed",
        divergence_rework_task_id=None, status=SimpleNamespace(value="active"),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _db(*results):
    """``db.execute`` yields the given values in order: a list → ``scalars().all()``,
    anything else → ``scalars().first()``."""
    calls = [0]

    async def execute(_stmt):
        i = calls[0]
        calls[0] += 1
        value = results[i] if i < len(results) else []
        scalars = MagicMock()
        scalars.all.return_value = value if isinstance(value, list) else []
        scalars.first.return_value = None if isinstance(value, list) else value
        res = MagicMock()
        res.scalars.return_value = scalars
        return res

    db = AsyncMock()
    db.execute = execute
    db.add = MagicMock()
    return db


@asynccontextmanager
async def _no_head_guard(*_a, **_kw):
    yield


def _common_patches():
    return (
        patch("app.core.room_git_flow._working_branch", new_callable=AsyncMock, return_value="dev"),
        patch.object(gd.wsd, "git_divergence_workspace", new_callable=AsyncMock,
                     return_value={"ok": True, "conflict": True}),
        patch.object(gd, "emit_event", new_callable=AsyncMock),
    )


# ── resolve ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_take_branch_merges_theirs_and_promotes_the_goal():
    goal = _goal()
    db = _db()
    wb, div, emit = _common_patches()
    with wb, div, emit as emitted, \
         patch("app.core.room_git_flow.keep_live_head", _no_head_guard), \
         patch.object(gd.wsd, "merge_workspace_branch", new_callable=AsyncMock,
                      return_value={"ok": True, "sha": "abc123"}) as merge, \
         patch("app.core.room_git_flow.finish_goal_promotion", new_callable=AsyncMock) as finish:
        res = await gd.resolve_goal_divergence(uuid4(), goal, db, "take_branch")

    assert res["ok"] is True and res["merge_commit"] == "abc123"
    assert merge.await_args.kwargs["theirs"] is True and merge.await_args.kwargs["target"] == "dev"
    assert goal.divergence_state == "resolved"
    finish.assert_awaited_once()
    assert finish.await_args.kwargs["sha"] == "abc123"
    assert finish.await_args.kwargs["via"] == "divergence_take_branch"
    meta = emitted.await_args.kwargs["metadata"]
    assert meta["subject"] == "goal" and meta["goal_id"] == str(goal.id) and meta["decision"] == "take_branch"


@pytest.mark.asyncio
async def test_take_branch_conflict_changes_nothing():
    goal = _goal()
    wb, div, emit = _common_patches()
    with wb, div, emit, \
         patch("app.core.room_git_flow.keep_live_head", _no_head_guard), \
         patch.object(gd.wsd, "merge_workspace_branch", new_callable=AsyncMock,
                      return_value={"ok": False, "conflict": True, "stderr": "modify/delete"}), \
         patch("app.core.room_git_flow.finish_goal_promotion", new_callable=AsyncMock) as finish:
        res = await gd.resolve_goal_divergence(uuid4(), goal, _db(), "take_branch")

    assert res["ok"] is False and "modify/delete" in res["detail"]
    assert goal.divergence_state == "reviewed"
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_rework_spawns_a_goalless_merge_task_and_retires_the_branch():
    goal = _goal()
    agent_id = uuid4()
    review = MagicMock(event_metadata={"analysis": {"rework_brief": "Keep the secret-store GetGitLabToken."}})
    # _rework_agent_id → agent, latest_goal_review → review, discard: goal tasks,
    # _live_session_branches → no sessions.
    db = _db(agent_id, review, [], [])
    wb, div, emit = _common_patches()
    with wb, div, emit, \
         patch.object(gd.wsd, "git_discard_branches_workspace", new_callable=AsyncMock,
                      return_value={"ok": True, "deleted": [GOAL],
                                    "backup_refs": {GOAL: "refs/legion/trash/goal-x"}}) as discard, \
         patch("app.core.proxy_session.request_task_dispatch", new_callable=AsyncMock, return_value="queued"):
        res = await gd.resolve_goal_divergence(uuid4(), goal, db, "rework", note="prefer the secret store")

    assert res["ok"] is True and res["decision"] == "rework"
    discard.assert_awaited_once()
    created = [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], Task)]
    assert len(created) == 1
    task = created[0]
    assert task.goal_id is None
    assert task.assigned_agent_id == agent_id
    assert "git merge refs/legion/trash/goal-x" in task.description
    assert "Keep the secret-store GetGitLabToken." in task.description
    assert "prefer the secret store" in task.description
    assert goal.branch_name is None
    assert goal.divergence_state == "resolved"
    assert goal.divergence_rework_task_id == task.id
    assert goal.review_state is None


@pytest.mark.asyncio
async def test_rework_without_an_agent_is_refused_before_touching_git():
    goal = _goal()
    wb, div, emit = _common_patches()
    with wb, div, emit, \
         patch.object(gd.wsd, "git_discard_branches_workspace", new_callable=AsyncMock) as discard:
        res = await gd.resolve_goal_divergence(uuid4(), goal, _db(None), "rework")

    assert res["ok"] is False
    discard.assert_not_awaited()
    assert goal.branch_name == GOAL


@pytest.mark.asyncio
async def test_delete_branch_takes_merged_task_branches_along():
    goal = _goal()
    merged_task = MagicMock(branch_name="task/aaaa1111", state=TaskState.COMPLETED, worktree=None,
                            divergence_state=None)
    db = _db([], [merged_task])  # live sessions, goal tasks
    wb, div, emit = _common_patches()
    with wb, div, emit, \
         patch.object(gd.wsd, "git_discard_branches_workspace", new_callable=AsyncMock,
                      return_value={"ok": True, "deleted": [GOAL, "task/aaaa1111"],
                                    "backup_refs": {GOAL: "refs/legion/trash/g", "task/aaaa1111": "refs/legion/trash/t"}}) as discard, \
         patch("app.core.branch_reconcile.reconcile_after_git_change", new_callable=AsyncMock) as rec:
        res = await gd.resolve_goal_divergence(uuid4(), goal, db, "delete_branch")

    assert res["ok"] is True and res["backup_ref"] == "refs/legion/trash/g"
    assert discard.await_args.kwargs["only_if_ancestor_of"] == GOAL
    assert merged_task.divergence_state == "resolved"
    assert goal.branch_name is None and goal.review_state == "rejected"
    assert goal.divergence_state == "resolved"
    rec.assert_awaited_once()


# ── reconcile ────────────────────────────────────────────────────────────────

def _lister(existing, merged):
    async def _list(_room_id, bases):
        if not bases:
            return [{"name": n} for n in sorted(existing)]
        return [{"name": n, "base": b, "merged": n in merged} for n, b in bases.items() if n in existing]

    return AsyncMock(side_effect=_list)


async def _reconcile(db, existing, merged=(), conflict=True, dry_run=False):
    with patch("app.core.room_git_flow._working_branch", new_callable=AsyncMock, return_value="dev"), \
         patch.object(br.wsd, "list_workspace_branches", _lister(existing, set(merged))), \
         patch.object(br.wsd, "git_divergence_workspace", new_callable=AsyncMock,
                      return_value={"ok": True, "conflict": conflict}), \
         patch.object(br, "emit_event", new_callable=AsyncMock) as emit, \
         patch.object(br, "_promote_goals_inline", new_callable=AsyncMock) as promote:
        out = await br._reconcile_goals(uuid4(), db, light=False, dry_run=dry_run)
    return out, emit, promote


@pytest.mark.asyncio
async def test_goal_branch_merged_by_hand_promotes_the_goal():
    goal = _goal()
    out, emit, promote = await _reconcile(_db([goal], []), {"main", "dev", GOAL}, merged={GOAL})

    assert out["goals_merged"] == [str(goal.id)]
    assert goal.divergence_state == "resolved"
    assert emit.await_args.kwargs["metadata"]["via"] == "reconciled"
    promote.assert_awaited_once()
    assert promote.await_args.args[1] == [(goal, None, "reconciled")]


@pytest.mark.asyncio
async def test_goal_branch_gone_closes_the_divergence():
    goal = _goal()
    out, _emit, promote = await _reconcile(_db([goal], []), {"main", "dev"})

    assert out["goals_gone"] == [str(goal.id)]
    assert goal.divergence_state == "resolved"
    promote.assert_not_awaited()


@pytest.mark.asyncio
async def test_goal_branch_that_merges_cleanly_now_is_cleared():
    goal = _goal(divergence_state="detected")
    out, _emit, _promote = await _reconcile(_db([goal], []), {"main", "dev", GOAL}, conflict=False)

    assert out["goals_cleared"] == [str(goal.id)]
    assert goal.divergence_state is None


@pytest.mark.asyncio
async def test_stuck_goal_review_falls_back_to_detected():
    goal = _goal(divergence_state="reviewing")
    # open goals, rework goals, DIVERGENCE_REVIEW_STARTED lookup (none)
    out, _emit, _promote = await _reconcile(_db([goal], [], None), {"main", "dev", GOAL})

    assert out["goals_unstuck"] == [str(goal.id)]
    assert goal.divergence_state == "detected"


@pytest.mark.asyncio
@pytest.mark.parametrize("state, promoted", [
    (TaskState.COMPLETED, True), (TaskState.CANCELLED, False), (TaskState.IN_PROGRESS, False),
])
async def test_goal_completes_once_its_merge_task_lands(state, promoted):
    task = SimpleNamespace(id=uuid4(), state=state, divergence_state=None, merge_commit="m1")
    goal = _goal(branch_name=None, divergence_state="resolved", review_state=None,
                 divergence_rework_task_id=task.id)
    db = _db([], [goal])
    db.get = AsyncMock(return_value=task)
    out, _emit, promote = await _reconcile(db, {"main", "dev"})

    if promoted:
        assert out["goals_reworked"] == [str(goal.id)]
        assert promote.await_args.args[1] == [(goal, "m1", "divergence_rework")]
    else:
        promote.assert_not_awaited()
    assert (goal.divergence_rework_task_id is None) == (state != TaskState.IN_PROGRESS)


@pytest.mark.asyncio
async def test_goal_dry_run_reports_and_writes_nothing():
    merged = _goal()
    task = SimpleNamespace(id=uuid4(), state=TaskState.COMPLETED, divergence_state=None, merge_commit="m1")
    waiting = _goal(branch_name=None, divergence_state="resolved", review_state=None,
                    divergence_rework_task_id=task.id)
    db = _db([merged], [waiting])
    db.get = AsyncMock(return_value=task)
    out, emit, promote = await _reconcile(db, {"main", "dev", GOAL}, merged={GOAL}, dry_run=True)

    assert out["goals_merged"] == [str(merged.id)]
    assert out["goals_reworked"] == [str(waiting.id)]
    assert merged.divergence_state != "resolved"
    assert waiting.divergence_rework_task_id == task.id
    emit.assert_not_awaited()
    promote.assert_not_awaited()
    db.commit.assert_not_awaited()


# ── ChatMaster prompt ────────────────────────────────────────────────────────

def test_chatmaster_is_told_not_to_spawn_conflict_tasks():
    from app.core.memory_layer import _KIND_HEADERS

    for kind in ("user_cm_p1", "user_cm_p2"):
        assert "BRANCH CONFLICTS" in _KIND_HEADERS[kind]
        assert "Divergence review" in _KIND_HEADERS[kind]
