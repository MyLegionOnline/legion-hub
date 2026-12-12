"""internal design notes E6 — checks on the merge result."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.core import branch_reconcile as br
from app.core import merge_checks as mc
from app.core import room_git_flow
from app.models.task import TaskState

ROOM = str(uuid4())
TIPS = ["d" * 40, "b" * 40]


@pytest.fixture(autouse=True)
def _clean_cache():
    mc.reset_verified_cache()
    yield
    mc.reset_verified_cache()


def _subject(**kw):
    base = dict(id=uuid4(), title="Token", divergence_state=None, divergence_kind=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _db():
    db = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    return db


def _preview(status, *, passed=True, ran=True, tips=TIPS, **extra):
    """A ``merge_preview_checks`` answer."""
    if status == "conflict":
        return {"preview": {"ok": False, "conflict": True, "tips": tips, "conflict_files": ["a.go"]}, "checks": None}
    if status == "busy":
        return {"preview": {"ok": False, "busy": True, "conflict": False}, "checks": None}
    checks = {"passed": passed, "ran": ran, "scope": "quick", "error": None, "results": [
        {"name": "go build", "exit_code": 0 if passed else 2, "timed_out": False,
         "tail": "" if passed else "config.go:324: GetGitLabToken redeclared in this block"},
    ] if ran else []}
    return {"preview": {"ok": True, "conflict": False, "sha": "p" * 40, "tips": tips, **extra}, "checks": checks}


class _Env:
    """Patches the room lookups, the workspaced calls and the events."""

    def __init__(self, *, working="dev", ci="workspace", previews=(), merges=(), listing=None):
        self.patches = [
            patch.object(room_git_flow, "_working_branch", AsyncMock(return_value=working)),
            patch.object(mc, "_ci_provider", AsyncMock(return_value=ci)),
            patch.object(room_git_flow, "_resolve_checks_env", AsyncMock(return_value=({}, {}))),
            patch("app.core.workspaced_client.merge_preview_checks", AsyncMock(side_effect=list(previews))),
            patch("app.core.workspaced_client.merge_workspace_branch", AsyncMock(side_effect=list(merges))),
            patch("app.core.workspaced_client.list_workspace_branches",
                  AsyncMock(return_value=listing if listing is not None else [])),
            patch("app.core.events.emit_event", AsyncMock()),
        ]

    def __enter__(self):
        mocks = [p.start() for p in self.patches]
        self.preview, self.merge, self.emit = mocks[3], mocks[4], mocks[6]
        return self

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


_OK = {"ok": True, "conflict": False, "sha": "m" * 40}


async def _merge(env_kw, **kw):
    args = dict(branch="task/a", target="dev", message="merge", strategy="theirs", scope="quick")
    args.update(kw)
    with _Env(**env_kw) as env:
        out = await mc.merge_with_checks(ROOM, _db(), **args)
    return out, env


# ── merge_with_checks ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_merge_outside_the_working_branch_is_not_checked():
    out, env = await _merge({"merges": [_OK]}, target="goal/g1")
    assert out["ok"] and out["merge_checks"]["status"] == mc.SKIPPED
    env.preview.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_ci_provider_merges_and_says_so():
    out, env = await _merge({"ci": "none", "merges": [_OK]})
    assert out["ok"] and out["merge_checks"]["status"] == mc.NOT_DECLARED
    env.preview.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_declared_checks_merges_and_says_so():
    out, env = await _merge({"previews": [_preview("ok", ran=False)], "merges": [_OK]})
    assert out["ok"] and out["merge_checks"]["status"] == mc.NOT_DECLARED
    assert "expected_tips" not in env.merge.await_args.kwargs


@pytest.mark.asyncio
async def test_passing_checks_merge_exactly_the_checked_tips():
    out, env = await _merge({"previews": [_preview("ok")], "merges": [_OK]})
    assert out["ok"] and out["merge_checks"]["status"] == mc.PASSED
    kwargs = env.merge.await_args.kwargs
    assert kwargs["expected_tips"] == tuple(TIPS)
    assert kwargs["theirs"] is True
    assert env.preview.await_args.kwargs["strategy"] == "theirs"
    assert env.preview.await_args.kwargs["scope"] == "quick"


@pytest.mark.asyncio
async def test_failing_checks_merge_nothing_and_park_the_task():
    task = _subject()
    out, env = await _merge({"previews": [_preview("ok", passed=False)]}, task=task)

    env.merge.assert_not_awaited()
    assert out["ok"] is False and out["conflict"] is True and out["checks_failed"] is True
    assert out["merge_checks"]["failed"] == ["go build"]
    assert task.divergence_state == "detected" and task.divergence_kind == mc.KIND_CHECKS_FAILED
    event = env.emit.await_args.kwargs
    assert event["event_type"] == mc.CHECKS_FAILED_EVENT
    assert event["metadata"]["tips"] == TIPS
    assert "redeclared" in event["metadata"]["tail"]
    assert event["metadata"]["task_id"] == str(task.id)


@pytest.mark.asyncio
async def test_a_goal_failure_is_recorded_on_the_goal():
    goal = _subject()
    out, env = await _merge(
        {"previews": [_preview("ok", passed=False)]}, goal=goal, strategy=None, scope="full",
    )
    assert out["checks_failed"] and goal.divergence_kind == mc.KIND_CHECKS_FAILED
    meta = env.emit.await_args.kwargs["metadata"]
    assert meta["subject"] == "goal" and meta["goal_id"] == str(goal.id) and meta["scope"] == "full"
    assert env.preview.await_args.kwargs["strategy"] is None


@pytest.mark.asyncio
async def test_a_target_that_moved_during_the_checks_is_checked_again():
    stale = {"ok": False, "stale": True}
    out, env = await _merge({"previews": [_preview("ok"), _preview("ok")], "merges": [stale, _OK]})
    assert out["ok"] and env.preview.await_count == 2 and env.merge.await_count == 2


@pytest.mark.asyncio
async def test_a_target_that_keeps_moving_is_refused():
    stale = {"ok": False, "stale": True}
    out, _env = await _merge({"previews": [_preview("ok"), _preview("ok")], "merges": [stale, stale]})
    assert out["ok"] is False and "kept moving" in out["stderr"]


@pytest.mark.asyncio
async def test_a_conflict_goes_to_the_real_merge():
    conflict = {"ok": False, "conflict": True}
    out, env = await _merge({"previews": [_preview("conflict")], "merges": [conflict]})
    assert out["conflict"] and not out.get("checks_failed")
    assert "expected_tips" not in env.merge.await_args.kwargs


@pytest.mark.asyncio
async def test_a_busy_tree_merges_nothing():
    out, env = await _merge({"previews": [_preview("busy")]})
    assert out["busy"] and not out["ok"]
    env.merge.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unreachable_preview_fails_open():
    with _Env(merges=[_OK]) as env:
        env.preview.side_effect = RuntimeError("404 no such route")
        out = await mc.merge_with_checks(
            ROOM, _db(), branch="task/a", target="dev", message=None, strategy="theirs", scope="quick",
        )
    assert out["ok"] and out["merge_checks"]["status"] == mc.UNAVAILABLE


@pytest.mark.asyncio
async def test_force_skips_the_checks_and_records_it():
    task = _subject()
    out, env = await _merge({"merges": [_OK]}, task=task, force=True)
    assert out["ok"] and out["merge_checks"]["status"] == mc.FORCED
    env.preview.assert_not_awaited()
    assert env.emit.await_args.kwargs["event_type"] == mc.CHECKS_BYPASSED_EVENT


@pytest.mark.asyncio
async def test_run_checks_false_is_a_plain_merge():
    out, env = await _merge({"merges": [_OK]}, run_checks=False)
    assert out["merge_checks"]["status"] == mc.SKIPPED
    env.preview.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_pass_for_the_same_tips_is_not_run_twice():
    listing = [{"name": "dev", "sha": TIPS[0]}, {"name": "goal/g1", "sha": TIPS[1]}]
    with _Env(previews=[_preview("ok")], merges=[_OK], listing=listing) as env:
        verdict = await mc.preview_checks(ROOM, _db(), branch="goal/g1", target="dev", scope="full")
        out = await mc.merge_with_checks(
            ROOM, _db(), branch="goal/g1", target="dev", message=None, strategy=None, scope="full",
        )
    assert verdict["status"] == mc.PASSED
    assert out["ok"] and out["merge_checks"] == {"status": mc.PASSED, "scope": "full", "cached": True}
    assert env.preview.await_count == 1
    assert env.merge.await_args.kwargs["expected_tips"] == tuple(TIPS)


# ── mark_checks_failed ───────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("state,kind,expected", [
    (None, None, "detected"),
    ("reviewed", "conflict", "detected"),        # the conflict card is stale now
    ("reviewed", "checks_failed", "reviewed"),   # same kind: the card still applies
    ("reviewing", "conflict", "reviewing"),      # a review in flight is left alone
])
async def test_marking_resets_a_review_of_another_kind(state, kind, expected):
    task = _subject(divergence_state=state, divergence_kind=kind)
    with patch("app.core.events.emit_event", AsyncMock()):
        await mc.mark_checks_failed(
            ROOM, _db(), task=task, branch="task/a", target="dev", scope="quick",
            checks={"results": [{"name": "go build", "exit_code": 1, "tail": "x"}]}, tips=TIPS,
        )
    assert task.divergence_state == expected and task.divergence_kind == mc.KIND_CHECKS_FAILED


# ── merge_task_branch ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_task_merge_with_failing_checks_emits_no_git_conflict(monkeypatch):
    monkeypatch.setattr(room_git_flow, "_working_branch", AsyncMock(return_value="dev"))
    monkeypatch.setattr(room_git_flow, "commit_working_tree", AsyncMock(return_value=None))
    monkeypatch.setattr("app.core.task_trees.tree_of_task", lambda task: None)
    monkeypatch.setattr(
        "app.core.workspaced_client.merge_workspace_branch",
        AsyncMock(return_value={"ok": True, "conflict": False, "sha": "r" * 40}),
    )
    failing = AsyncMock(return_value={"ok": False, "conflict": True, "checks_failed": True, "merge_checks": {}})
    monkeypatch.setattr("app.core.merge_checks.merge_with_checks", failing)
    emit = AsyncMock()
    monkeypatch.setattr("app.core.events.emit_event", emit)
    tid = uuid4()
    task = SimpleNamespace(id=tid, goal_id=None, branch_name=f"task/{tid}", title="T", merge_commit=None,
                           worktree=None)

    out = await room_git_flow._merge_task_branch(ROOM, task, None)

    assert out["checks_failed"] and out["target"] == "dev"
    assert failing.await_args.kwargs["scope"] == "quick" and failing.await_args.kwargs["task"] is task
    assert not any(c.kwargs.get("event_type") == "GIT_CONFLICT" for c in emit.await_args_list)
    assert task.merge_commit is None


# ── reconciliation ───────────────────────────────────────────────────────────

def _reconcile_db(tasks, failure_meta):
    calls = [0]

    async def execute(_stmt):
        i = calls[0]
        calls[0] += 1
        scalars = MagicMock()
        if i == 0:
            scalars.all.return_value = tasks
        else:
            scalars.first.return_value = SimpleNamespace(event_metadata=failure_meta)
        res = MagicMock()
        res.scalars.return_value = scalars
        return res

    db = AsyncMock()
    db.execute = execute
    db.add = MagicMock()
    return db


async def _reconcile(task, shas, failure_meta):
    async def _list(_room, bases):
        if not bases:
            return [{"name": n, "sha": s} for n, s in shas.items()]
        return [{"name": n, "base": b, "merged": False} for n, b in bases.items()]

    with patch.object(br.wsd, "list_workspace_branches", AsyncMock(side_effect=_list)), \
         patch.object(br.wsd, "git_divergence_workspace", AsyncMock(return_value={"ok": True, "conflict": False})) as div, \
         patch("app.core.room_git_flow.resolve_task_base", AsyncMock(return_value="dev")), \
         patch.object(br, "emit_event", AsyncMock()) as emit, \
         patch.object(br, "_complete_goals_inline", AsyncMock()):
        out = await br._reconcile_tasks(uuid4(), _reconcile_db([task], failure_meta), light=False)
    return out, div, emit


def _failed_task():
    t = MagicMock()
    t.id, t.branch_name, t.goal_id = uuid4(), "task/a", None
    t.state, t.divergence_state, t.divergence_kind = TaskState.WAITING_REVIEW, "detected", "checks_failed"
    return t


@pytest.mark.asyncio
async def test_a_clean_merge_tree_does_not_clear_failed_checks():
    t = _failed_task()
    out, div, _emit = await _reconcile(t, {"dev": TIPS[0], "task/a": TIPS[1]}, {"tips": TIPS})
    assert out["cleared"] == [] and t.divergence_state == "detected"
    div.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_checks_clear_once_a_side_moved():
    t = _failed_task()
    out, _div, emit = await _reconcile(t, {"dev": "e" * 40, "task/a": TIPS[1]}, {"tips": TIPS})
    assert out["cleared"] == [str(t.id)]
    assert t.divergence_state is None and t.divergence_kind is None
    assert emit.await_args.kwargs["metadata"]["decision"] == "cleared"


# ── divergence review ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_review_digest_carries_the_failed_checks(monkeypatch):
    from app.core import divergence_review as dr

    monkeypatch.setattr(room_git_flow, "_task_base_branch", AsyncMock(return_value="dev"))
    monkeypatch.setattr(dr.wsd, "git_divergence_workspace", AsyncMock(return_value={
        "ok": True, "branch": "task/a", "base": "dev", "conflict": False,
    }))
    failure = SimpleNamespace(event_metadata={
        "scope": "quick", "failed_checks": ["go build"], "tail": "GetGitLabToken redeclared",
    })
    monkeypatch.setattr(mc, "latest_checks_failure", AsyncMock(return_value=failure))
    task = SimpleNamespace(id=uuid4(), title="T", description="", branch_name="task/a",
                           divergence_kind="checks_failed")

    ctx = await dr.build_divergence_context(ROOM, task, _db())

    assert ctx["kind"] == "checks_failed"
    assert "CHECKS FAILED ON THE MERGE RESULT" in ctx["digest"] and "redeclared" in ctx["digest"]
    fallback = dr.checks_fallback_analysis(ctx["checks"], branch="task/a", base="dev", report=ctx["report"])
    assert fallback["recommendation"] == "rework"
    assert "go build" in fallback["rework_brief"] and "git merge dev" in fallback["rework_brief"]


@pytest.mark.asyncio
async def test_take_branch_after_failed_checks_merges_without_them(monkeypatch):
    from app.core import divergence_review as dr

    monkeypatch.setattr(room_git_flow, "_task_base_branch", AsyncMock(return_value="dev"))
    monkeypatch.setattr(dr.wsd, "git_divergence_workspace", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(dr, "_release_task_tree", AsyncMock())
    monkeypatch.setattr(dr, "_emit_resolved", AsyncMock())
    monkeypatch.setattr(dr, "emit_event", AsyncMock())
    monkeypatch.setattr(dr, "_maybe_complete_goal", AsyncMock())
    monkeypatch.setattr(dr, "_reconcile_room", AsyncMock())
    monkeypatch.setattr(room_git_flow, "_current_branch", AsyncMock(return_value="dev"))
    monkeypatch.setattr(room_git_flow, "return_head_to_live_work", AsyncMock())
    monkeypatch.setattr("app.core.remote_divergence.close_merged_pull_rework", AsyncMock())
    merge = AsyncMock(return_value={**_OK, "merge_checks": {"status": mc.FORCED}})
    monkeypatch.setattr(mc, "merge_with_checks", merge)
    task = SimpleNamespace(id=uuid4(), title="T", branch_name="task/a", goal_id=None,
                           divergence_state="reviewed", divergence_kind="checks_failed",
                           state=TaskState.WAITING_REVIEW, merge_commit=None)

    out = await dr.resolve_divergence(ROOM, task, _db(), "take_branch")

    assert out["ok"] and merge.await_args.kwargs["force"] is True
    assert task.divergence_state == "resolved" and task.state == TaskState.COMPLETED
