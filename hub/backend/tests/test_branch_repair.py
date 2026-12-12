"""internal design notes E7 — repair of already tangled rooms."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.api.v1.git import (
    BranchNodeOut, GitConnectionOut, GitEntityOut, GitFlowOut, GitStateOut,
)
from app.core import branch_repair as rep
from app.models.goal import GoalStatus


def _db(*results):
    """Each ``execute`` returns the next list via ``.scalars().all()``."""
    queue = list(results)

    async def execute(_stmt):
        rows = queue.pop(0) if queue else []
        res = MagicMock()
        res.scalars.return_value.all.return_value = rows
        return res

    db = AsyncMock()
    db.execute = execute
    db.add = MagicMock()
    return db


def _goal(branch, status=GoalStatus.COMPLETED, title="Goal"):
    return SimpleNamespace(id=uuid4(), branch_name=branch, status=status, title=title)


def _task(branch, goal_id=None, title="Task"):
    return SimpleNamespace(id=uuid4(), branch_name=branch, goal_id=goal_id, title=title)


def _node(name, kind, **kw):
    return BranchNodeOut(name=name, kind=kind, base=kw.pop("base", "dev"), **kw)


def _state(children):
    dev = BranchNodeOut(name="dev", kind="dev", base="main", children=children)
    main = BranchNodeOut(name="main", kind="main", children=[dev])
    return GitStateOut(
        connection=GitConnectionOut(),
        flow=GitFlowOut(working_branch="dev", release_branch="main", promote_policy="manual"),
        branches=[main],
        gates=[],
    )


def _ent(type_, title="T"):
    return GitEntityOut(type=type_, id=str(uuid4()), title=title, state="completed")


def _listing(names):
    return AsyncMock(return_value=[{"name": n} for n in names])


async def _repair(db, *, names, state, plan=None, reconcile=None, dry_run=False):
    plan = plan or {"ok": True, "working_branch": "dev", "candidates": [], "skipped": []}
    reconcile = reconcile or AsyncMock(return_value={})
    with patch.object(rep.wsd, "list_workspace_branches", _listing(names)), \
         patch("app.core.room_git_flow._working_branch", new_callable=AsyncMock, return_value="dev"), \
         patch("app.core.branch_reconcile.reconcile_divergence", reconcile), \
         patch("app.api.v1.git.build_git_state", new_callable=AsyncMock, return_value=state), \
         patch("app.core.branch_cleanup.plan_cleanup", new_callable=AsyncMock, return_value=plan) as pc, \
         patch.object(rep, "emit_event", new_callable=AsyncMock) as emit:
        res = await rep.repair_branches(uuid4(), db, via="panel", dry_run=dry_run)
    return res, emit, pc


@pytest.mark.asyncio
async def test_unreachable_workspace_changes_nothing():
    db = _db()
    with patch.object(rep.wsd, "list_workspace_branches", _listing([])), \
         patch("app.core.room_git_flow._working_branch", new_callable=AsyncMock, return_value="dev"), \
         patch.object(rep, "emit_event", new_callable=AsyncMock) as emit:
        res = await rep.repair_branches(uuid4(), db)
    assert res["ok"] is False and "not reachable" in res["error"]
    emit.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_dead_goal_branch_records_are_cleared():
    dead = _goal("goal/dead", title="Old goal")
    active = _goal("goal/gone", status=GoalStatus.ACTIVE, title="Live goal")
    alive = _goal("goal/alive")
    t_live = _task("task/a", goal_id=dead.id)
    t_gone = _task("task/b", goal_id=dead.id)
    db = _db([dead, active, alive], [t_live, t_gone])

    res, emit, _ = await _repair(
        db, names={"main", "dev", "goal/alive", "task/a"}, state=_state([]),
    )

    assert dead.branch_name is None and active.branch_name is None
    assert alive.branch_name == "goal/alive"
    fixed = {f["name"]: f for f in res["fixed"]}
    assert set(fixed) == {"goal/dead", "goal/gone"}
    assert fixed["goal/dead"]["rebased"] == ["task/a"]
    assert "task/a" in fixed["goal/dead"]["detail"]
    assert "new goal branch" in fixed["goal/gone"]["detail"]
    assert "new goal branch" not in fixed["goal/dead"]["detail"]
    meta = emit.await_args.kwargs["metadata"]
    assert emit.await_args.kwargs["event_type"] == "BRANCHES_REPAIRED"
    assert len(meta["fixed"]) == 2 and meta["via"] == "panel"


@pytest.mark.asyncio
async def test_reconcile_outcomes_cleanup_and_review_in_one_card():
    task = _task("task/m", title="Merged by hand")
    goal = _goal("goal/g", title="Goal G")
    reconcile = AsyncMock(return_value={
        "merged": [str(task.id)], "gone": [], "goals_cleared": [str(goal.id)],
    })
    # 1: goals with branch_name (none dead), 2: task titles, 3: goal titles.
    db = _db([], [task], [goal])
    state = _state([
        _node("task/d", "task", diverged=True, divergence_state="detected",
              divergence_kind="conflict", entity=_ent("task", "Diverged")),
        _node("task/c", "task", diverged=True, divergence_kind="checks_failed"),
        _node("task/r", "task", action="return_to_review"),
        _node("task/x", "task", diverged=True, merged=True),
        _node("task/y", "task", diverged=True, retired=True),
        _node("task/ok", "task", action="merge"),
    ])
    plan = {
        "ok": True, "working_branch": "dev",
        "candidates": [{"name": "task/old", "kind": "task", "merged_into": "dev"}],
        "skipped": [{"name": "task/w", "kind": "task", "reason": "its task is waiting_review"}],
    }

    res, emit, pc = await _repair(db, names={"main", "dev"}, state=state, plan=plan, reconcile=reconcile)

    assert res["ok"] is True
    reconcile.assert_awaited_once()
    assert reconcile.await_args.kwargs == {"dry_run": False}  # full pass, not light
    assert pc.await_args.kwargs["state"] is state
    whats = {f["what"]: f for f in res["fixed"]}
    assert whats["divergence_merged"]["title"] == "Merged by hand"
    assert whats["divergence_merged"]["name"] == "task/m"
    assert whats["divergence_goals_cleared"]["subject"] == "goal"
    assert whats["divergence_goals_cleared"]["title"] == "Goal G"
    review = {r["name"]: r for r in res["needs_review"]}
    assert set(review) == {"task/d", "task/c", "task/r"}
    assert "Divergence review" in review["task/d"]["reason"]
    assert "checks fail" in review["task/c"]["reason"]
    assert "closed task" in review["task/r"]["reason"]
    assert res["cleanup"]["candidates"][0]["name"] == "task/old"
    assert res["summary"] == (
        "Branch repair: 2 record(s) fixed, 1 merged branch(es) can be deleted, "
        "3 branch(es) need a review."
    )
    assert emit.await_args.kwargs["content"] == res["summary"]
    db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_failed_reconciliation_is_a_warning_not_a_failure():
    db = _db([])
    reconcile = AsyncMock(side_effect=RuntimeError("boom"))
    res, emit, _ = await _repair(db, names={"main", "dev"}, state=_state([]), reconcile=reconcile)
    assert res["ok"] is True
    assert any("boom" in w for w in res["warnings"])
    assert res["summary"] == "Branch repair: no stale records."
    emit.assert_awaited_once()


def test_format_report_lists_every_section():
    text = rep.format_report({
        "ok": True, "summary": "Branch repair: 1 record(s) fixed.",
        "fixed": [{"subject": "goal", "title": "G", "name": "goal/g", "detail": "cleared"}],
        "cleanup": {
            "candidates": [{"name": "task/a", "merged_into": "dev"}],
            "skipped": [{"name": "task/b", "reason": "live"}],
        },
        "needs_review": [{"name": "task/c", "reason": "diverged from dev"}],
        "warnings": ["w"],
    })
    for part in ("fixed: goal 'G' (goal/g)", "can be deleted: task/a", "merged but kept: task/b",
                 "needs review: task/c", "warning: w", "git_cleanup_merged"):
        assert part in text
    assert rep.format_report({"ok": False, "error": "down"}) == "Error: down"


def test_repair_tool_is_a_deferred_dialogue_only_cm_tool():
    from app.core.tool_offer import cm_dialogue_offer
    from app.core.tools import REGISTRY
    from app.core.tools.registry import DIALOGUE_ONLY_TOOLS

    tool = REGISTRY.get("git_repair_branches")
    assert tool is not None and tool.roles == frozenset({"cm"}) and tool.offer_group == "git"
    assert "git_repair_branches" in DIALOGUE_ONLY_TOOLS
    offer = cm_dialogue_offer(REGISTRY, None)
    assert offer is not None and "git_repair_branches" in offer.deferred


@pytest.mark.asyncio
async def test_repair_tool_reports_as_text():
    from app.core.tools import REGISTRY

    ctx = SimpleNamespace(room_id=uuid4(), session_id=uuid4(), db=_db(), mcp_user_id=uuid4())
    res = {"ok": True, "summary": "Branch repair: no stale records.", "fixed": [],
           "cleanup": {"candidates": [], "skipped": []}, "needs_review": [], "warnings": []}
    with patch("app.core.branch_repair.repair_branches", new_callable=AsyncMock, return_value=res) as rb:
        out = await REGISTRY.get("git_repair_branches").execute(ctx, {})
    assert out == "Branch repair: no stale records."
    assert rb.await_args.kwargs["via"] == "chatmaster"


@pytest.mark.asyncio
async def test_repair_result_fits_the_response_model():
    from app.api.v1.git import GitRepairResponse

    dead = _goal("goal/dead")
    db = _db([dead], [])
    state = _state([_node("task/d", "task", diverged=True, entity=_ent("task"))])
    plan = {
        "ok": True, "working_branch": "dev",
        "candidates": [{"name": "task/old", "kind": "task", "base": "dev", "merged_into": "dev",
                        "title": "", "entity_type": None, "entity_id": None}],
        "skipped": [],
    }
    res, _, _ = await _repair(db, names={"main", "dev"}, state=state, plan=plan)
    out = GitRepairResponse(**res)
    assert out.ok and out.fixed[0].what == "goal_branch_cleared"
    assert out.cleanup.candidates[0].name == "task/old"
    assert out.needs_review[0].name == "task/d"


# ── dry run (E8) ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_dry_run_reports_without_writing_or_posting():
    dead = _goal("goal/dead", title="Old goal")
    task = _task("task/m", title="Merged by hand")
    stuck = _task("task/s", title="Stuck review")
    reconcile = AsyncMock(return_value={"merged": [str(task.id)], "unstuck": [str(stuck.id)]})
    # 1: goals with branch_name, 2: tasks of dead goals, 3: task titles.
    db = _db([dead], [], [task, stuck])
    state = _state([
        _node("task/m", "task", diverged=True, divergence_state="reviewed", entity=_ent("task")),
        _node("task/s", "task", diverged=True, divergence_state="reviewing", entity=_ent("task")),
        _node("task/d", "task", diverged=True, entity=_ent("task")),
    ])

    res, emit, _ = await _repair(
        db, names={"main", "dev", "task/m", "task/s", "task/d"}, state=state, reconcile=reconcile,
        dry_run=True,
    )

    assert res["ok"] is True and res["dry_run"] is True
    assert dead.branch_name == "goal/dead"
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
    emit.assert_not_awaited()
    assert reconcile.await_args.kwargs == {"dry_run": True}
    assert {f["what"] for f in res["fixed"]} == {
        "goal_branch_cleared", "divergence_merged", "divergence_unstuck",
    }
    # task/m would be closed by the reconciliation: not "needs review"; a reset
    # stuck review (task/s) still needs one.
    assert [r["name"] for r in res["needs_review"]] == ["task/s", "task/d"]
    assert res["summary"].startswith("Branch repair (report only, nothing changed): 3 record(s) would be fixed")
    text = rep.format_report(res)
    assert "would fix: goal 'Old goal' (goal/dead)" in text
    assert "Nothing was changed" in text


@pytest.mark.asyncio
async def test_repair_tool_passes_dry_run():
    from app.core.tools import REGISTRY

    ctx = SimpleNamespace(room_id=uuid4(), session_id=uuid4(), db=_db(), mcp_user_id=uuid4())
    res = {"ok": True, "dry_run": True, "summary": "s", "fixed": [],
           "cleanup": {"candidates": [], "skipped": []}, "needs_review": [], "warnings": []}
    with patch("app.core.branch_repair.repair_branches", new_callable=AsyncMock, return_value=res) as rb:
        await REGISTRY.get("git_repair_branches").execute(ctx, {"dry_run": True})
    assert rb.await_args.kwargs["dry_run"] is True
