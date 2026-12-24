"""Git of a pipeline run against PostgreSQL (internal design notes E4).

workspaced is faked: the tests set what the run branch's diff and the merge
return and check what the engine does — the run branch, node tasks based on
it, landing (merge, final review, nothing to merge, conflict, reject), the
queue held by a run waiting for its review, and a node finished without a
ChatMaster review.

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_git_db.py
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

from app.core.pipelines import landing
from app.core.pipelines import runs as engine
from app.models.pipeline import (
    RUN_CANCELLED,
    RUN_FAILED,
    RUN_QUEUED,
    RUN_RUNNING,
    RUN_SUCCEEDED,
    RUN_WAITING_REVIEW,
    PipelineRun,
)
from app.models.task import DispatchStatus, TaskState
from tests.test_pipeline_runs_db import (  # noqa: F401 — fixtures
    AGENT,
    _by,
    _finish_task,
    _pipeline,
    _room,
    _tasks,
    _tick,
    db,
    dispatched,
    needs_db,
)

pytestmark = [pytest.mark.db, needs_db, pytest.mark.asyncio]

_REAL_ENSURE_BRANCH = engine._ensure_branch


class FakeGit:
    def __init__(self) -> None:
        self.branches: list[tuple[str, str | None]] = []
        self.diff = " a.txt | 1 +\n 1 file changed"
        self.diff_by_ref: dict[str, str] = {}
        self.merges: list[dict] = []
        self.merge_results: list[dict] = []
        self.dropped: list[str] = []
        self.checks = {"ran": False}
        self.review_checks: list = []


@pytest.fixture
def git(monkeypatch):
    from app.core import room_git_flow as rgf
    from app.core import workspaced_client as wsd

    fake = FakeGit()

    async def create_branch(room_id, name, base=None):
        fake.branches.append((name, base))
        return {"ok": True}

    async def diff(room_id, from_ref=None, to_ref=None, **kw):
        assert kw.get("merge_base") is True
        return {"diff": fake.diff_by_ref.get(to_ref, fake.diff)}

    async def merge(room_id, name, message=None, target=None, theirs=True, **kw):
        fake.merges.append({"name": name, "target": target, "theirs": theirs})
        return fake.merge_results.pop(0) if fake.merge_results else {"ok": True, "sha": "abc123"}

    async def discard(room_id, branch, *, working_branch=None):
        fake.dropped.append(branch)
        return {"ok": True}

    async def checks(room_id, scope="quick", ref=None, **kw):
        return fake.checks

    @contextlib.asynccontextmanager
    async def keep_head(room_id, db, *, merged_branch=None):
        yield

    async def no_promotion(room_id, db):
        return None

    monkeypatch.setattr(wsd, "create_workspace_branch", create_branch)
    monkeypatch.setattr(wsd, "git_diff_workspace", diff)
    monkeypatch.setattr(wsd, "merge_workspace_branch", merge)
    monkeypatch.setattr(wsd, "git_discard_branch_workspace", discard)
    monkeypatch.setattr(wsd, "run_workspace_checks", checks)
    monkeypatch.setattr(rgf, "keep_live_head", keep_head)
    monkeypatch.setattr(rgf, "maybe_open_promotion", no_promotion)
    # Checks run in the test's own session, not a background task.
    monkeypatch.setattr(landing, "start_review_checks", fake.review_checks.append)
    return fake


@pytest.fixture
def real_branch(monkeypatch, dispatched):  # noqa: F811
    """Undo the runs-test stub: these tests want the run branch cut for real."""
    monkeypatch.setattr(engine, "_ensure_branch", _REAL_ENSURE_BRANCH)
    return dispatched


def two_steps(final_review: bool = True) -> dict:
    return {
        "roles": {"dev": {}},
        "settings": {"final_review": final_review},
        "nodes": [
            {**AGENT, "key": "write", "prompt": "Write"},
            {**AGENT, "key": "check", "depends_on": ["write"], "prompt": "Check"},
        ],
    }


async def _start(db, spec, name="Daily digest"):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, spec, name=name)
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual", created_by=user_id)
    return run, pdef


async def _complete_all(db, run):
    for _ in range(3):
        for t in await _tasks(db, run):
            if t.state in (TaskState.ASSIGNED, TaskState.IN_PROGRESS) \
                    and t.dispatch_status != DispatchStatus.BLOCKED:
                await _finish_task(db, t)
    return await _tick(db, run)


async def test_run_branch_and_node_base(db, real_branch, git):
    from app.core.room_git_flow import _task_base_branch, ensure_task_branch

    run, _ = await _start(db, two_steps())
    assert run.run_branch == f"pipeline/daily-digest-{str(run.id)[:8]}"
    assert git.branches[0] == (run.run_branch, "dev")

    write = _by(await _tasks(db, run), "write")
    assert await _task_base_branch(run.room_id, write, db) == run.run_branch
    await ensure_task_branch(run.room_id, write, db)
    assert git.branches[-1] == (f"task/{write.id}", run.run_branch)


async def test_final_review_then_approve_merges(db, real_branch, git):
    run, _ = await _start(db, two_steps(final_review=True))
    run = await _complete_all(db, run)
    assert run.status == RUN_WAITING_REVIEW
    assert run.state["review"]["stage"] == landing.REVIEW_TESTING
    assert run.state["review"]["outcome"] == RUN_SUCCEEDED
    assert run.state["waiting_human"] is True
    assert git.review_checks == [run.id] and git.merges == []

    await landing.finish_review_checks(run.id, db)
    await db.refresh(run)
    assert run.state["review"]["stage"] == landing.REVIEW_WAITING
    assert run.state["review"]["ci_status"] == "passed"

    run = await engine.resolve_review(run, db, decision="approve")
    assert run.status == RUN_SUCCEEDED and run.finished_at is not None
    assert git.merges == [{"name": run.run_branch, "target": "dev", "theirs": False}]
    assert run.state["git"]["status"] == landing.GIT_MERGED
    assert all(t.merge_commit == "abc123" for t in await _tasks(db, run))


async def test_no_final_review_merges_at_once(db, real_branch, git):
    run, _ = await _start(db, two_steps(final_review=False))
    run = await _complete_all(db, run)
    assert run.status == RUN_SUCCEEDED
    assert len(git.merges) == 1 and git.review_checks == []
    assert run.state["git"]["merge_commit"] == "abc123"


async def test_no_changes_drops_the_branch(db, real_branch, git):
    git.diff = ""
    run, _ = await _start(db, two_steps(final_review=True))
    run = await _complete_all(db, run)
    assert run.status == RUN_SUCCEEDED
    assert git.merges == [] and git.dropped == [run.run_branch]
    assert run.state["git"]["status"] == landing.GIT_EMPTY


async def test_empty_run_drops_node_branches_without_changes(db, real_branch, git):
    """An empty run leaves no task/<id> branch of its nodes behind (dev 2026-12-06),
    but a node branch with work of its own stays."""
    git.diff = ""
    run, _ = await _start(db, two_steps(final_review=True))
    tasks = await _tasks(db, run)
    for t in tasks:
        t.branch_name = f"task/{t.id}"
        db.add(t)
    await db.commit()
    kept = f"task/{tasks[1].id}"
    git.diff_by_ref[kept] = " b.txt | 2 +\n 1 file changed"
    run = await _complete_all(db, run)
    assert run.state["git"]["status"] == landing.GIT_EMPTY
    assert git.dropped == [run.run_branch, f"task/{tasks[0].id}"]
    assert kept not in git.dropped


async def test_conflict_waits_then_approve(db, real_branch, git):
    git.merge_results = [{"ok": False, "conflict": True}]
    run, _ = await _start(db, two_steps(final_review=False))
    run = await _complete_all(db, run)
    assert run.status == RUN_WAITING_REVIEW
    assert run.state["review"]["conflict"] is True

    git.merge_results = [{"ok": False, "conflict": True}]
    with pytest.raises(landing.ReviewError) as err:
        await engine.resolve_review(run, db, decision="approve")
    assert err.value.code == "conflict"
    await db.refresh(run)
    assert run.status == RUN_WAITING_REVIEW

    run = await engine.resolve_review(run, db, decision="approve")  # resolved by hand
    assert run.status == RUN_SUCCEEDED and len(git.merges) == 3


async def test_red_checks_need_force(db, real_branch, git):
    git.checks = {"ran": True, "passed": False, "results": []}
    run, _ = await _start(db, two_steps())
    run = await _complete_all(db, run)
    await landing.finish_review_checks(run.id, db)
    await db.refresh(run)
    with pytest.raises(landing.ReviewError) as err:
        await engine.resolve_review(run, db, decision="approve")
    assert err.value.code == "ci_not_passed"
    run = await engine.resolve_review(run, db, decision="approve", force=True)
    assert run.status == RUN_SUCCEEDED


async def test_reject_keeps_the_branch(db, real_branch, git):
    run, _ = await _start(db, two_steps())
    run = await _complete_all(db, run)
    await landing.finish_review_checks(run.id, db)
    run = await engine.resolve_review(run, db, decision="reject", note="wrong tone")
    assert run.status == RUN_FAILED and "wrong tone" in run.error
    assert git.merges == [] and git.dropped == []
    assert run.state["git"]["status"] == landing.GIT_KEPT


async def test_cancelled_run_keeps_its_work_unmerged(db, real_branch, git):
    run, _ = await _start(db, two_steps())
    await _finish_task(db, _by(await _tasks(db, run), "write"))
    run = await engine.cancel_run(run, db)
    assert run.status == RUN_CANCELLED
    assert git.merges == [] and run.state["git"]["status"] == landing.GIT_KEPT


async def test_review_holds_the_room_queue(db, real_branch, git):
    run, pdef = await _start(db, two_steps())
    second, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    assert second.status == RUN_QUEUED
    run = await _complete_all(db, run)
    assert run.status == RUN_WAITING_REVIEW
    await db.refresh(second)
    assert second.status == RUN_QUEUED

    await landing.finish_review_checks(run.id, db)
    await engine.resolve_review(run, db, decision="approve")
    second = await db.get(PipelineRun, second.id, populate_existing=True)
    assert second.status == RUN_RUNNING


async def test_node_finishes_without_chatmaster_review(db, real_branch, git, monkeypatch):
    from app.core import room_git_flow as rgf
    from app.core.proxy_session import _finish_pipeline_node

    merged: list = []

    async def fake_merge(room_id, task, db):
        merged.append(task.id)
        return {"ok": True, "sha": "n1", "target": "pipeline/x"}

    monkeypatch.setattr(rgf, "merge_task_branch", fake_merge)
    run, _ = await _start(db, two_steps())
    tasks = await _tasks(db, run)
    write, check = _by(tasks, "write"), _by(tasks, "check")
    closed = SimpleNamespace(is_open=False)

    await _finish_pipeline_node(closed, closed, write, run.room_id, db)
    await db.commit()
    await db.refresh(write)
    await db.refresh(check)
    assert write.state == TaskState.COMPLETED and merged == [write.id]
    assert check.dispatch_status != DispatchStatus.BLOCKED
    assert check.id in real_branch  # released and dispatched


async def test_node_merge_conflict_waits_on_a_person(db, real_branch, git, monkeypatch):
    from app.core import room_git_flow as rgf
    from app.core.proxy_session import _finish_pipeline_node

    async def conflict(room_id, task, db):
        return {"ok": False, "conflict": True, "target": "pipeline/x"}

    monkeypatch.setattr(rgf, "merge_task_branch", conflict)
    run, _ = await _start(db, two_steps())
    write = _by(await _tasks(db, run), "write")
    closed = SimpleNamespace(is_open=False)
    await _finish_pipeline_node(closed, closed, write, run.room_id, db)
    await db.commit()
    await db.refresh(write)
    assert write.state == TaskState.WAITING_REVIEW
    run = await _tick(db, run)
    assert run.status == RUN_RUNNING and run.state["waiting_human"] is True


@pytest.fixture
def by_hand(monkeypatch, git):
    """The Git panel's merge of a kept branch: the listing, the checks, the reconcile."""
    from app.core import branch_reconcile, merge_checks
    from app.core import workspaced_client as wsd

    calls = SimpleNamespace(merges=[], result={"ok": True, "sha": "hand1"}, merged=False)

    async def listing(room_id, bases):
        return [{"name": n, "merged": calls.merged} for n in bases]

    async def merge(room_id, db, **kw):
        calls.merges.append(kw)
        return calls.result

    async def reconcile(room_id, db):
        return None

    monkeypatch.setattr(wsd, "list_workspace_branches", listing)
    monkeypatch.setattr(merge_checks, "merge_with_checks", merge)
    monkeypatch.setattr(branch_reconcile, "reconcile_after_git_change", reconcile)
    return calls


async def _cancelled(db):
    run, _ = await _start(db, two_steps())
    await _finish_task(db, _by(await _tasks(db, run), "write"))
    return await engine.cancel_run(run, db)


async def test_kept_branch_merges_by_hand(db, real_branch, git, by_hand):
    run = await _cancelled(db)
    assert await engine.merge_run_branch(run, db) == "dev"
    call = by_hand.merges[0]
    assert (call["branch"], call["target"], call["strategy"], call["scope"]) == \
        (run.run_branch, "dev", None, "quick")
    await db.refresh(run)
    assert run.status == RUN_CANCELLED
    assert run.state["git"]["status"] == landing.GIT_MERGED
    assert _by(await _tasks(db, run), "write").merge_commit == "hand1"


@pytest.mark.parametrize("result,code", [
    ({"ok": False, "conflict": True}, "conflict"),
    ({"ok": False, "conflict": True, "checks_failed": True}, "checks_failed"),
])
async def test_kept_branch_that_does_not_merge_stays_kept(db, real_branch, git, by_hand, result, code):
    run = await _cancelled(db)
    by_hand.result = result
    with pytest.raises(landing.ReviewError) as err:
        await engine.merge_run_branch(run, db)
    assert err.value.code == code
    await db.refresh(run)
    assert run.status == RUN_CANCELLED and run.state["git"]["status"] == landing.GIT_KEPT


async def test_merge_by_hand_never_bypasses_the_run(db, real_branch, git, by_hand):
    run, _ = await _start(db, two_steps())
    with pytest.raises(landing.ReviewError) as err:
        await engine.merge_run_branch(run, db)
    assert err.value.code == "not_finished"
    run = await _complete_all(db, run)
    with pytest.raises(landing.ReviewError) as err:
        await engine.merge_run_branch(run, db)
    assert err.value.code == "checks_running"
    await landing.finish_review_checks(run.id, db)
    await db.refresh(run)
    await engine.merge_run_branch(run, db)
    assert run.status == RUN_SUCCEEDED
    assert by_hand.merges == [] and len(git.merges) == 1  # approved, not merged around
