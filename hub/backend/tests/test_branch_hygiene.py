"""internal design notes E0 — the 2026-12-10 room, backend side.

Tests marked ``xfail(strict=True)`` are the red ones: each names the stage that
turns it green and must lose its marker there (strict: an unexpected pass
fails the run). The git side of the same case is in
``workspaced/tests/test_branch_hygiene.py``.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.api.v1 import git as git_api
from app.core import room_git_flow as flow
from app.models.task import TaskState

GOAL = "goal/g1-gitlab-token"


# ── helpers ──────────────────────────────────────────────────────────────────

def _room():
    r = MagicMock()
    r.id = uuid4()
    r.git_config = {}
    r.creator_id = uuid4()
    return r


def _task(room_id, branch, *, goal_id=None, state=TaskState.COMPLETED, divergence_state=None):
    t = MagicMock()
    t.id = uuid4()
    t.room_id = room_id
    t.branch_name = branch
    t.state = state
    t.goal_id = goal_id
    t.pipeline_run_id = None
    t.title = f"Task {branch}"
    t.ci_status = None
    t.risk = None
    t.divergence_state = divergence_state
    t.worktree = None
    return t


def _goal(room_id, branch, *, status="completed", review_state=None, divergence_state=None):
    g = MagicMock()
    g.id = uuid4()
    g.room_id = room_id
    g.branch_name = branch
    g.title = "GitLab token"
    g.review_state = review_state
    g.review_ci_status = None
    g.status = MagicMock(value=status)
    g.divergence_state = divergence_state
    return g


def _db(*rows_by_call):
    """db.execute() yielding successive scalars().all()/first() results."""
    idx = [0]
    results = list(rows_by_call)

    async def execute(_stmt):
        i = idx[0]
        idx[0] += 1
        rows = results[i] if i < len(results) else []
        scalars = MagicMock()
        scalars.all.return_value = rows if isinstance(rows, list) else [rows]
        scalars.first.return_value = (
            rows[0] if isinstance(rows, list) and rows else (None if isinstance(rows, list) else rows)
        )
        res = MagicMock()
        res.scalars.return_value = scalars
        res.all.return_value = []
        return res

    db = AsyncMock()
    db.execute = execute
    db.add = MagicMock()
    return db


def _git_listing(existing: set[str], merged_into: dict[str, set[str]]):
    """A stand-in for workspaced ``git_list_branches``: ``existing`` are the local
    branches; ``merged_into[base]`` the branches already in that base. A base that
    does not exist gives what workspaced gives today: rev-list fails → all None."""

    def _list(_room_id, bases):
        out = []
        for name in sorted(existing):
            base = bases.get(name)
            if base is None or base not in existing:
                out.append({"name": name, "base": base, "ahead": None, "behind": None, "merged": None})
                continue
            merged = name in merged_into.get(base, set())
            out.append({"name": name, "base": base, "ahead": 0 if merged else 2,
                        "behind": 3, "merged": merged})
        return out

    return AsyncMock(side_effect=_list)


def _flat(state: git_api.GitStateOut) -> dict[str, git_api.BranchNodeOut]:
    result: dict[str, git_api.BranchNodeOut] = {}

    def _walk(nodes):
        for n in nodes:
            result[n.name] = n
            _walk(n.children)

    _walk(state.branches)
    return result


def _parent_of(state: git_api.GitStateOut, name: str):
    def _walk(nodes, parent):
        for n in nodes:
            if n.name == name:
                return parent
            found = _walk(n.children, n.name)
            if found is not None:
                return found
        return None

    return _walk(state.branches, None)


async def _state(room, db, lister):
    with patch.object(git_api.wsd, "list_workspace_branches", lister), \
         patch.object(git_api.wsd, "git_ahead_behind_remote_workspace", new_callable=AsyncMock, return_value=None), \
         patch.object(git_api.wsd, "git_release_remote_status", new_callable=AsyncMock, return_value=None):
        return await git_api.build_git_state(room.id, db)


# ── Item 1: task branches of a deleted goal ──────────────────────────────────

@pytest.mark.asyncio
async def test_task_branches_of_deleted_goal_are_merged_under_dev():
    """The goal branch was merged into dev and deleted; goal.branch_name still
    names it. The task branches are in dev: merged=True, under dev, with arrows."""
    room = _room()
    goal = _goal(room.id, GOAL)
    tasks = [_task(room.id, b, goal_id=goal.id) for b in ("task/aaaa1111", "task/bbbb2222")]
    names = {"main", "dev", *(t.branch_name for t in tasks)}  # GOAL is gone
    lister = _git_listing(names, {"dev": {t.branch_name for t in tasks}})

    db = _db(tasks, [goal], [], None, [], [])
    db.get = AsyncMock(return_value=room)
    state = await _state(room, db, lister)

    for t in tasks:
        node = _flat(state)[t.branch_name]
        assert node.merged is True
        assert node.base == "dev"
        assert node.ahead == 0 and node.behind is not None
        assert _parent_of(state, t.branch_name) == "dev"


@pytest.mark.asyncio
async def test_deleting_goal_branch_forgets_it_on_the_goal():
    room, user = _room(), MagicMock(id=uuid4())
    goal = _goal(room.id, GOAL, status="active")
    db = _db([], [], [goal])  # live sessions, task lookup (none), goal lookup
    db.get = AsyncMock(return_value=room)

    with patch.object(git_api, "_verify_membership", new_callable=AsyncMock), \
         patch.object(git_api, "emit_event", new_callable=AsyncMock), \
         patch.object(git_api.wsd, "git_discard_branch_workspace", new_callable=AsyncMock,
                      return_value={"ok": True, "deleted": True, "backup_ref": "refs/legion/trash/g@t"}), \
         patch.object(git_api.wsd, "git_discard_branches_workspace", new_callable=AsyncMock,
                      return_value={"ok": True, "deleted": [GOAL], "kept": []}, create=True):
        res = await git_api.delete_git_branch(room.id, GOAL, db=db, current_user=user)

    assert res.ok is True
    assert goal.branch_name is None


@pytest.mark.asyncio
async def test_task_base_of_deleted_goal_is_working_branch():
    """rework / take_branch / Gate 1 all read the base here; a dead goal branch
    sends them against a ref that does not exist."""
    room = _room()
    goal = _goal(room.id, GOAL)
    task = _task(room.id, "task/aaaa1111", goal_id=goal.id)

    with patch.object(flow, "_working_branch", new_callable=AsyncMock, return_value="dev"), \
         patch.object(flow, "_load_goal", new_callable=AsyncMock, return_value=goal), \
         patch("app.core.workspaced_client.list_workspace_branches",
               _git_listing({"main", "dev", "task/aaaa1111"}, {"dev": {"task/aaaa1111"}})), \
         patch("app.core.workspaced_client.git_branch_exists_workspace",
               new_callable=AsyncMock, return_value=False, create=True):
        base = await flow._task_base_branch(room.id, task, AsyncMock())

    assert base == "dev"


# ── Item 2: divergence lives in the DB, not in git ───────────────────────────

@pytest.mark.asyncio
async def test_reviewed_divergence_merged_by_hand_is_not_diverged():
    room = _room()
    task = _task(room.id, "task/cccc3333", state=TaskState.WAITING_REVIEW, divergence_state="reviewed")
    lister = _git_listing({"main", "dev", task.branch_name}, {"dev": {task.branch_name}})

    db = _db([task], [], [], None, [], [])
    db.get = AsyncMock(return_value=room)
    state = await _state(room, db, lister)

    node = _flat(state)[task.branch_name]
    assert node.merged is True
    assert node.diverged is False


# ── Item 3: a goal → dev conflict has no review ──────────────────────────────

@asynccontextmanager
async def _no_head_guard(*_a, **_kw):
    yield


@pytest.mark.asyncio
async def test_goal_to_dev_conflict_marks_goal_diverged():
    goal = SimpleNamespace(
        id=uuid4(), title="GitLab token", branch_name=GOAL,
        review_state="waiting_review", divergence_state=None,
    )
    room = _room()
    db = AsyncMock()
    db.add = MagicMock()

    with patch.object(flow, "_load_room", new_callable=AsyncMock, return_value=room), \
         patch.object(flow, "keep_live_head", _no_head_guard), \
         patch("app.core.workspaced_client.merge_workspace_branch", new_callable=AsyncMock,
               return_value={"ok": False, "conflict": True, "stderr": "CONFLICT (content): config.go"}), \
         patch("app.core.events.emit_event", new_callable=AsyncMock) as emit:
        res = await flow._promote_goal_branch_to_dev(room.id, goal, db, rid=room.id, log_prefix="t")

    assert res["ok"] is False and res["conflict"] is True
    assert "GIT_CONFLICT" in {c.kwargs.get("event_type") for c in emit.call_args_list}
    assert goal.divergence_state == "detected"


@pytest.mark.asyncio
async def test_diverged_goal_branch_shows_review():
    room = _room()
    goal = _goal(room.id, GOAL, review_state="waiting_review", divergence_state="detected")
    lister = _git_listing({"main", "dev", GOAL}, {})

    db = _db([], [goal], [], None, [goal], [])
    db.get = AsyncMock(return_value=room)
    state = await _state(room, db, lister)

    node = _flat(state)[GOAL]
    assert node.diverged is True
    assert node.divergence_state == "detected"


@pytest.mark.asyncio
@pytest.mark.parametrize("status, creates", [("completed", False), ("cancelled", False), ("active", True)])
async def test_goal_without_branch_gets_one_only_while_active(status, creates):
    """E1: after its branch is deleted a closed goal does not grow a new one
    (late work lands on dev); an active goal gets a fresh branch off dev."""
    room = _room()
    goal = _goal(room.id, None, status=status)
    db = AsyncMock()
    db.add = MagicMock()

    with patch.object(flow, "_working_branch", new_callable=AsyncMock, return_value="dev"), \
         patch("app.core.workspaced_client.create_workspace_branch", new_callable=AsyncMock) as create:
        base = await flow.ensure_goal_branch(room.id, goal, db)

    assert create.await_count == (1 if creates else 0)
    if creates:
        assert base.startswith("goal/") and goal.branch_name == base
    else:
        assert base == "dev" and goal.branch_name is None
