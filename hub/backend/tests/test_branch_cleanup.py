"""internal design notes E4 — cleanup and merge as Legion actions."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.api.v1.git import (
    BranchNodeOut, GitConnectionOut, GitEntityOut, GitFlowOut, GitStateOut,
)
from app.core import branch_cleanup as bc
from app.models.goal import GoalStatus
from app.models.task import TaskState


def _node(name, kind, *, base="dev", merged=True, entity=None, can_delete=True, **kw):
    return BranchNodeOut(
        name=name, kind=kind, base=base, merged=merged, entity=entity,
        can_delete=can_delete, **kw,
    )


def _ent(type_, state, title="T"):
    return GitEntityOut(type=type_, id=str(uuid4()), title=title, state=state)


def _state(children):
    dev = BranchNodeOut(name="dev", kind="dev", base="main", children=children)
    main = BranchNodeOut(name="main", kind="main", children=[dev])
    return GitStateOut(
        connection=GitConnectionOut(),
        flow=GitFlowOut(working_branch="dev", release_branch="main", promote_policy="manual"),
        branches=[main],
        gates=[],
    )


def _task(branch, state=TaskState.COMPLETED, **kw):
    return SimpleNamespace(
        id=uuid4(), branch_name=branch, state=state, worktree=kw.get("worktree"),
        divergence_state=kw.get("divergence_state"),
    )


def _goal(branch, status=GoalStatus.COMPLETED, review_state=None):
    return SimpleNamespace(
        id=uuid4(), branch_name=branch, status=status, review_state=review_state,
        divergence_state=None,
    )


def _db(*results):
    """Each ``execute`` returns the next list: ``.scalars().all()`` or ``.all()``."""
    queue = list(results)

    async def execute(_stmt):
        rows = queue.pop(0) if queue else []
        res = MagicMock()
        res.scalars.return_value.all.return_value = rows
        res.all.return_value = rows
        return res

    db = AsyncMock()
    db.execute = execute
    db.add = MagicMock()
    return db


def _skip(node, **kw):
    args = dict(worktree=False, working_sha="w", sha="s", task=None, goal=None,
                run_status=None, run_terminal=False)
    args.update(kw)
    return bc.skip_reason(node, **args)


# ── skip_reason ──────────────────────────────────────────────────────────────

def test_finished_task_branch_may_go():
    assert _skip(_node("task/a", "task"), task=_task("task/a")) is None


@pytest.mark.parametrize("state", [TaskState.WAITING_REVIEW, TaskState.IN_PROGRESS, TaskState.BLOCKED])
def test_unfinished_task_branch_stays(state):
    assert "its task is" in _skip(_node("task/a", "task"), task=_task("task/a", state))


def test_task_tree_and_open_review_keep_the_branch():
    assert "own tree" in _skip(_node("task/a", "task"), task=_task("task/a", worktree="aaaa"))
    assert "divergence" in _skip(
        _node("task/a", "task"), task=_task("task/a", divergence_state="reviewed"),
    )
    assert "task tree" in _skip(_node("task/a", "task"), worktree=True)


def test_goal_rules():
    node = _node("goal/g", "goal")
    assert _skip(node, goal=_goal("goal/g")) is None
    assert "active" in _skip(node, goal=_goal("goal/g", GoalStatus.ACTIVE))
    assert "review" in _skip(node, goal=_goal("goal/g", review_state="waiting_review"))


def test_live_session_running_pipeline_and_fresh_other_branch_stay():
    live = _node("session/x", "session", entity=_ent("session", "live"), can_delete=False)
    assert "live session" in _skip(live)
    assert _skip(_node("session/y", "session")) is None
    assert "pipeline run" in _skip(_node("pipeline/r", "pipeline"), run_status="running")
    assert _skip(_node("pipeline/r", "pipeline"), run_status="succeeded", run_terminal=True) is None
    assert "same commit" in _skip(_node("feature", "other"), sha="w")
    assert _skip(_node("feature", "other"), sha="old") is None


# ── plan_cleanup ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_plan_splits_candidates_and_skipped():
    state = _state([
        _node("goal/g", "goal", entity=_ent("goal", "completed"), children=[
            _node("task/a", "task", base="goal/g", entity=_ent("task", "completed")),
        ]),
        _node("task/b", "task", entity=_ent("task", "waiting_review")),
        _node("task/c", "task", merged=False, entity=_ent("task", "completed")),
    ])
    merged = {"working_sha": "w", "branches": [
        {"name": "goal/g", "sha": "1", "merged_into": "dev", "worktree": False},
        {"name": "task/a", "sha": "2", "merged_into": "goal/g", "worktree": False},
        {"name": "task/b", "sha": "3", "merged_into": "dev", "worktree": False},
        {"name": "task/c", "sha": "4", "merged_into": None, "worktree": False},
    ]}
    db = _db(
        [_task("task/a"), _task("task/b", TaskState.WAITING_REVIEW), _task("task/c")],
        [_goal("goal/g")],
    )
    with patch("app.api.v1.git.build_git_state", new_callable=AsyncMock, return_value=state), \
         patch.object(bc.wsd, "git_merged_branches_workspace", new_callable=AsyncMock,
                      return_value=merged) as lister:
        plan = await bc.plan_cleanup(uuid4(), db)

    assert plan["ok"]
    assert [c["name"] for c in plan["candidates"]] == ["goal/g", "task/a"]
    assert plan["candidates"][1]["merged_into"] == "goal/g"
    assert [(s["name"], s["reason"]) for s in plan["skipped"]] == [("task/b", "its task is waiting_review")]
    bases = lister.await_args.args[1]
    assert bases["task/a"] == "goal/g" and "dev" not in bases and "main" not in bases


@pytest.mark.asyncio
async def test_plan_reports_unreachable_workspace():
    with patch("app.api.v1.git.build_git_state", new_callable=AsyncMock, return_value=_state([])), \
         patch.object(bc.wsd, "git_merged_branches_workspace", new_callable=AsyncMock, return_value=None):
        plan = await bc.plan_cleanup(uuid4(), _db())
    assert plan["ok"] is False and plan["error"]


# ── apply_cleanup ────────────────────────────────────────────────────────────

def _plan(*names, skipped=()):
    return {
        "ok": True, "working_branch": "dev",
        "candidates": [{"name": n, "base": "dev", "merged_into": "dev"} for n in names],
        "skipped": [{"name": n, "reason": "its task is in_progress"} for n in skipped],
    }


@pytest.mark.asyncio
async def test_apply_deletes_and_detaches_entities():
    task = _task("task/a")
    goal = _goal("goal/g")
    db = _db([task], [goal])
    discard = AsyncMock(return_value={
        "ok": True, "deleted": ["task/a", "goal/g"], "kept": [],
        "backup_refs": {"task/a": "refs/legion/trash/a", "goal/g": "refs/legion/trash/g"},
    })
    with patch.object(bc, "plan_cleanup", new_callable=AsyncMock,
                      return_value=_plan("task/a", "goal/g", skipped=["task/b"])), \
         patch.object(bc.wsd, "git_discard_merged_workspace", discard), \
         patch.object(bc, "emit_event", new_callable=AsyncMock) as emit, \
         patch("app.core.branch_reconcile.reconcile_after_git_change", new_callable=AsyncMock) as rec:
        res = await bc.apply_cleanup(uuid4(), db, names=["task/a", "goal/g", "task/b"], via="chatmaster")

    assert res["deleted"] == ["task/a", "goal/g"]
    assert {"name": "task/b", "reason": "its task is in_progress"} in res["kept"]
    assert discard.await_args.args[1] == {"task/a": "dev", "goal/g": "dev"}
    assert task.divergence_state == "resolved"
    assert goal.branch_name is None
    assert emit.await_args.kwargs["event_type"] == "BRANCHES_CLEANED"
    assert emit.await_args.kwargs["metadata"]["via"] == "chatmaster"
    rec.assert_awaited_once()


@pytest.mark.asyncio
async def test_apply_with_nothing_chosen_touches_nothing():
    discard = AsyncMock()
    with patch.object(bc, "plan_cleanup", new_callable=AsyncMock, return_value=_plan()), \
         patch.object(bc.wsd, "git_discard_merged_workspace", discard):
        res = await bc.apply_cleanup(uuid4(), _db(), names=["task/x"])
    discard.assert_not_awaited()
    assert res["deleted"] == [] and res["kept"] == [{"name": "task/x", "reason": "not merged"}]


@pytest.mark.asyncio
async def test_apply_busy_tree_is_a_409():
    with patch.object(bc, "plan_cleanup", new_callable=AsyncMock, return_value=_plan("task/a")), \
         patch.object(bc.wsd, "git_discard_merged_workspace",
                      AsyncMock(side_effect=bc.wsd.WorkspaceGitBusyError("busy"))):
        with pytest.raises(bc.BranchActionError) as exc:
            await bc.apply_cleanup(uuid4(), _db())
    assert exc.value.status == 409


# ── merge ────────────────────────────────────────────────────────────────────

def test_merge_refusals():
    state = _state([])
    assert "release branch" in bc.merge_refusal(_node("main", "main"), state)
    assert "already merged" in bc.merge_refusal(_node("task/a", "task", action="merge"), state)
    diverged = _node("task/a", "task", merged=False, diverged=True, action="merge")
    assert "divergence review" in bc.merge_refusal(diverged, state)
    active = _node("goal/g", "goal", merged=False, entity=_ent("goal", "active"))
    assert "goal is active" in bc.merge_refusal(active, state)
    assert bc.merge_refusal(_node("task/a", "task", merged=False, action="merge"), state) is None


@pytest.mark.asyncio
async def test_merge_branch_routes_loose_branch_to_working_branch():
    state = _state([_node("feature", "other", merged=False, action="merge")])
    with patch("app.api.v1.git.build_git_state", new_callable=AsyncMock, return_value=state), \
         patch.object(bc, "_merge_loose", new_callable=AsyncMock, return_value={"ok": True}) as loose:
        await bc.merge_branch(uuid4(), "feature", _db())
    assert loose.await_args.args[1] == "feature"
    assert loose.await_args.args[3] == "dev"


@pytest.mark.asyncio
async def test_merge_branch_unknown_is_404():
    with patch("app.api.v1.git.build_git_state", new_callable=AsyncMock, return_value=_state([])):
        with pytest.raises(bc.BranchActionError) as exc:
            await bc.merge_branch(uuid4(), "task/none", _db())
    assert exc.value.status == 404


# ── ChatMaster tools ─────────────────────────────────────────────────────────

def test_git_tools_are_deferred_dialogue_only_cm_tools():
    from app.core.tool_offer import cm_dialogue_offer
    from app.core.tools import REGISTRY
    from app.core.tools.registry import DIALOGUE_ONLY_TOOLS

    names = {"git_branches_status", "git_cleanup_merged", "git_merge_branch"}
    for name in names:
        tool = REGISTRY.get(name)
        assert tool is not None and tool.roles == frozenset({"cm"}) and tool.offer_group == "git"
    assert names <= DIALOGUE_ONLY_TOOLS
    offer = cm_dialogue_offer(REGISTRY, None)
    assert offer is not None and names <= offer.deferred


def _ctx():
    return SimpleNamespace(room_id=uuid4(), session_id=uuid4(), db=_db(), mcp_user_id=uuid4())


@pytest.mark.asyncio
async def test_cleanup_tool_dry_run_never_asks():
    from app.core.tools._git_branches import GitCleanupMergedTool

    with patch.object(bc, "plan_cleanup", new_callable=AsyncMock,
                      return_value=_plan("task/a", skipped=["task/b"])), \
         patch("app.core.tools._git_branches._ask", new_callable=AsyncMock) as ask, \
         patch.object(bc, "apply_cleanup", new_callable=AsyncMock) as apply:
        out = await GitCleanupMergedTool().execute(_ctx(), {})
    ask.assert_not_awaited()
    apply.assert_not_awaited()
    assert "task/a" in out and "task/b" in out


@pytest.mark.asyncio
async def test_cleanup_tool_apply_needs_the_persons_yes():
    from app.core.tools._git_branches import GitCleanupMergedTool

    with patch.object(bc, "plan_cleanup", new_callable=AsyncMock, return_value=_plan("task/a")), \
         patch("app.core.tools._git_branches._ask", new_callable=AsyncMock, return_value=False), \
         patch.object(bc, "apply_cleanup", new_callable=AsyncMock) as apply:
        out = await GitCleanupMergedTool().execute(_ctx(), {"apply": True})
    apply.assert_not_awaited()
    assert "did not approve" in out

    with patch.object(bc, "plan_cleanup", new_callable=AsyncMock, return_value=_plan("task/a")), \
         patch("app.core.tools._git_branches._ask", new_callable=AsyncMock, return_value=True), \
         patch.object(bc, "apply_cleanup", new_callable=AsyncMock, return_value={
             "deleted": ["task/a"], "kept": [], "backup_refs": {},
         }) as apply:
        out = await GitCleanupMergedTool().execute(_ctx(), {"apply": True})
    assert apply.await_args.kwargs["names"] == ["task/a"]
    assert "Deleted: task/a" in out


@pytest.mark.asyncio
async def test_merge_tool_refuses_diverged_without_asking():
    from app.core.tools._git_branches import GitMergeBranchTool

    state = _state([_node("task/a", "task", merged=False, diverged=True, action="merge")])
    with patch("app.api.v1.git.build_git_state", new_callable=AsyncMock, return_value=state), \
         patch("app.core.tools._git_branches._ask", new_callable=AsyncMock) as ask:
        out = await GitMergeBranchTool().execute(_ctx(), {"name": "task/a"})
    ask.assert_not_awaited()
    assert out.startswith("Error: not merged") and "divergence review" in out
