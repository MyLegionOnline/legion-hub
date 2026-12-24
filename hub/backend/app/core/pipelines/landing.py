"""Git of a pipeline run (internal design notes E4, R4, R5).

A run works on its own branch ``pipeline/<slug>-<run8>``, cut from the room's
working branch when the run starts (:func:`room_git_flow.ensure_pipeline_branch`).
Node tasks branch off it and fold back into it without a ChatMaster review
(``proxy_session._finish_pipeline_node``). When every node has settled, the
run *lands* once:

* nothing changed on the branch → the branch is dropped, no merge;
* ``final_review`` on (the default) → the run waits for one review
  (``waiting_review``): the full checks run on the branch, a person approves
  (clean merge into the working branch) or rejects (the branch is kept,
  nothing merged);
* ``final_review`` off → the branch merges into the working branch at once;
* a merge conflict → the run waits in ``waiting_review`` with the conflict
  noted; it is resolved in git and approved again.

A ``failed`` or ``cancelled`` run does not land: its branch is kept when it
holds work, dropped when it does not. A person may still merge a kept branch
from the Git panel (:func:`merge_kept_branch`): the quick checks run on the
merge result, a conflict merges nothing, and the run keeps its status.

What the landing decided is kept in ``run.state["git"]``; an open review in
``run.state["review"]``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pipelines import spec as pspec
from app.models.pipeline import (
    RUN_CANCELLED,
    RUN_FAILED,
    RUN_TERMINAL_STATUSES,
    RUN_WAITING_REVIEW,
    PipelineDef,
    PipelineRun,
)

logger = logging.getLogger(__name__)

PIPELINE_RUN_REVIEW_OPENED = "PIPELINE_RUN_REVIEW_OPENED"
PIPELINE_RUN_MERGED = "PIPELINE_RUN_MERGED"

# land_run() verdicts
LANDED = "landed"     # the run may finish now
WAITING = "waiting"   # the run waits for its review
RETRY = "retry"       # git was not reachable — try again on the next pass

# run.state["git"]["status"]
GIT_MERGED = "merged"
GIT_EMPTY = "empty"          # no changes — branch dropped
GIT_KEPT = "kept"            # not merged, branch kept (failed/cancelled/rejected run)
GIT_UNAVAILABLE = "unavailable"  # git did not answer; branch left as it was

# run.state["review"]["stage"]
REVIEW_TESTING = "testing"
REVIEW_WAITING = "waiting"

# Give up landing after this many passes that could not reach git (~1 min
# with the watchdog's 5 s cycle); the run then finishes with the branch kept.
_MAX_LANDING_ATTEMPTS = 12

# Checks running for a review, by run id (one process; a restart re-runs them).
_CHECKS: dict[UUID, asyncio.Task] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _git_state(run: PipelineRun, **values: Any) -> None:
    state = dict(run.state or {})
    state["git"] = {**(state.get("git") or {}), **values}
    run.state = state


async def _flow(run: PipelineRun, db: AsyncSession):
    from app.core.room_git_flow import _load_room, get_flow_config

    return get_flow_config(await _load_room(run.room_id, db))


async def _pdef_name(run: PipelineRun, db: AsyncSession) -> str:
    pdef = await db.get(PipelineDef, run.def_id)
    return pdef.name if pdef is not None else str(run.def_id)


async def _diff_stat(run: PipelineRun, working_branch: str) -> str:
    """The run's own changes (from the merge base), as ``git diff --stat``."""
    from app.core import workspaced_client as wsd

    resp = await wsd.git_diff_workspace(
        str(run.room_id), from_ref=working_branch, to_ref=run.run_branch,
        stat=True, merge_base=True,
    )
    diff = resp.get("diff", "") if isinstance(resp, Mapping) else str(resp)
    return (diff or "").strip()


async def _drop_branch(run: PipelineRun, working_branch: str) -> None:
    from app.core import workspaced_client as wsd

    try:
        await wsd.git_discard_branch_workspace(
            str(run.room_id), run.run_branch, working_branch=working_branch,
        )
    except Exception:
        logger.warning("pipelines: could not drop branch %s of run %s", run.run_branch, run.id,
                       exc_info=True)


async def _drop_empty_node_branches(run: PipelineRun, working_branch: str, db: AsyncSession) -> None:
    """Drop the ``task/<id>`` branches of the run's nodes that hold no change.

    A node merges its branch into the run branch, not into the working branch;
    when the run is empty and its branch is dropped, those node branches stayed
    in the git panel as unmerged work that was not there (dev, 2026-12-06).
    A node branch with changes of its own (a failed node's partial work) stays.
    """
    from app.core import workspaced_client as wsd
    from app.models.task import Task

    branches = sorted({
        t.branch_name for t in (
            await db.execute(select(Task).where(Task.pipeline_run_id == run.id))
        ).scalars().all()
        if t.branch_name and t.branch_name not in (working_branch, run.run_branch)
    })
    for branch in branches:
        try:
            resp = await wsd.git_diff_workspace(
                str(run.room_id), from_ref=working_branch, to_ref=branch,
                stat=True, merge_base=True,
            )
            diff = resp.get("diff", "") if isinstance(resp, Mapping) else str(resp)
            if (diff or "").strip():
                continue
            await wsd.git_discard_branch_workspace(
                str(run.room_id), branch, working_branch=working_branch,
            )
        except Exception:
            logger.warning("pipelines: node branch %s of run %s was left as it is", branch, run.id,
                           exc_info=True)


async def land_run(run: PipelineRun, spec: dict, outcome: str, db: AsyncSession) -> str:
    """Land a run whose nodes all settled with *outcome*; see the module doc.

    Returns :data:`LANDED` (the caller finishes the run with *outcome*),
    :data:`WAITING` (the run now waits for its review) or :data:`RETRY`.
    Commits.
    """
    if not run.run_branch:
        return LANDED
    flow = await _flow(run, db)
    try:
        diff_stat = await _diff_stat(run, flow.working_branch)
    except Exception as exc:
        attempts = int(((run.state or {}).get("git") or {}).get("attempts") or 0) + 1
        if attempts < _MAX_LANDING_ATTEMPTS:
            logger.warning("pipelines: run %s cannot read its branch yet (%s/%s): %s",
                           run.id, attempts, _MAX_LANDING_ATTEMPTS, exc)
            _git_state(run, attempts=attempts)
            db.add(run)
            await db.commit()
            return RETRY
        _git_state(run, status=GIT_UNAVAILABLE, error=str(exc)[:500])
        db.add(run)
        await db.commit()
        return LANDED

    if not diff_stat:
        await _drop_branch(run, flow.working_branch)
        await _drop_empty_node_branches(run, flow.working_branch, db)
        _git_state(run, status=GIT_EMPTY)
        db.add(run)
        await db.commit()
        return LANDED

    if outcome in (RUN_FAILED, RUN_CANCELLED):
        _git_state(run, status=GIT_KEPT)
        db.add(run)
        await db.commit()
        return LANDED

    if pspec.settings_of(spec).get("final_review", True):
        await open_run_review(run, outcome, diff_stat, db)
        return WAITING

    result = await _merge_into_working(run, flow.working_branch, db)
    if result.get("conflict"):
        await _wait_on_conflict(run, outcome, diff_stat, db)
        return WAITING
    if not result.get("ok"):
        _git_state(run, status=GIT_KEPT, error=(result.get("error") or "merge failed")[:500])
        db.add(run)
        await db.commit()
    return LANDED


async def keep_unlanded_branch(run: PipelineRun, db: AsyncSession) -> None:
    """A run stopped before it settled (cancel, timeout, quota): keep or drop its branch."""
    if not run.run_branch or ((run.state or {}).get("git") or {}).get("status"):
        return
    flow = await _flow(run, db)
    try:
        diff_stat = await _diff_stat(run, flow.working_branch)
    except Exception:
        logger.info("pipelines: run %s stopped; its branch %s was left as it is",
                    run.id, run.run_branch)
        return
    if diff_stat:
        _git_state(run, status=GIT_KEPT)
    else:
        await _drop_branch(run, flow.working_branch)
        await _drop_empty_node_branches(run, flow.working_branch, db)
        _git_state(run, status=GIT_EMPTY)
    db.add(run)


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------


async def _merge_into_working(
    run: PipelineRun, working_branch: str, db: AsyncSession, *, by_hand: bool = False,
) -> dict:
    """Clean ``merge --no-ff`` of the run branch into the working branch.

    ``by_hand`` — the kept branch of a finished run: no review checked it, so
    the room's quick checks run on the merge result first.
    """
    from app.core import workspaced_client as wsd
    from app.core.events import emit_event
    from app.core.room_git_flow import keep_live_head

    name = await _pdef_name(run, db)
    message = f"merge pipeline: {run.run_branch} → {working_branch} — {name}"
    try:
        async with keep_live_head(run.room_id, db, merged_branch=run.run_branch):
            if by_hand:
                from app.core.merge_checks import merge_with_checks

                merge = await merge_with_checks(
                    run.room_id, db, branch=run.run_branch, target=working_branch,
                    message=message, strategy=None, scope="quick", working_branch=working_branch,
                )
            else:
                merge = await wsd.merge_workspace_branch(
                    str(run.room_id), run.run_branch, target=working_branch, theirs=False,
                    message=message,
                )
    except Exception as exc:
        logger.warning("pipelines: merge of run %s failed: %s", run.id, exc)
        return {"ok": False, "error": str(exc)}

    if merge.get("checks_failed"):  # MERGE_CHECKS_FAILED is already emitted
        await db.commit()
        failed = ", ".join((merge.get("merge_checks") or {}).get("failed") or []) or "the checks"
        return {"ok": False, "checks_failed": True, "error": f"{failed} fail on the merge result"}
    if merge.get("conflict"):
        await emit_event(
            room_id=run.room_id,
            event_type="GIT_CONFLICT",
            content=(
                f'Conflict while merging pipeline run "{name}" ({run.run_branch}) '
                f"into {working_branch} — "
                + ("nothing was merged." if by_hand else "resolve it, then approve the run again.")
            ),
            db=db,
            metadata={"pipeline_run_id": str(run.id), "branch": run.run_branch,
                      "target": working_branch},
        )
        return {"ok": False, "conflict": True}
    if not merge.get("ok"):
        return {"ok": False, "error": merge.get("stderr") or "merge failed"}

    sha = merge.get("sha")
    await _stamp_task_merges(run, sha, db)
    _git_state(run, status=GIT_MERGED, merge_commit=sha, target=working_branch)
    db.add(run)
    await db.commit()
    await emit_event(
        room_id=run.room_id,
        event_type=PIPELINE_RUN_MERGED,
        content=f'Pipeline run "{name}" merged into {working_branch} ({run.run_branch}).',
        db=db,
        metadata={"pipeline_id": str(run.def_id), "pipeline_run_id": str(run.id),
                  "branch": run.run_branch, "target": working_branch, "merge_commit": sha},
    )
    try:
        from app.core.room_git_flow import maybe_open_promotion

        await maybe_open_promotion(str(run.room_id), db)
    except Exception:
        logger.warning("pipelines: promotion hook failed for run %s", run.id, exc_info=True)
    return {"ok": True, "merge_commit": sha}


async def merge_kept_branch(run: PipelineRun, db: AsyncSession) -> str:
    """Merge the unmerged branch of a finished run; returns the target branch.

    The run keeps its status (a cancelled run stays cancelled). Raises
    :class:`ReviewError` when nothing was merged.
    """
    from app.core import workspaced_client as wsd

    if run.status not in RUN_TERMINAL_STATUSES:
        raise ReviewError("not_finished", f"the run is {run.status}: its branch merges when it finishes")
    working = (await _flow(run, db)).working_branch
    branch = run.run_branch
    info = next(
        (b for b in await wsd.list_workspace_branches(str(run.room_id), {branch: working})
         if b.get("name") == branch), None,
    ) if branch else None
    if info is None:
        raise ReviewError("no_branch", "the branch of this run is not in the workspace")
    if info.get("merged") is True:
        raise ReviewError("already_merged", f"{branch} is already merged into {working}")
    result = await _merge_into_working(run, working, db, by_hand=True)
    if result.get("checks_failed"):
        raise ReviewError("checks_failed", f"{result['error']} — nothing was merged")
    if result.get("conflict"):
        await db.commit()
        raise ReviewError("conflict", f"{branch} conflicts with {working} — nothing was merged")
    if not result.get("ok"):
        raise ReviewError("merge_failed", result.get("error") or "merge failed")
    return working


async def _stamp_task_merges(run: PipelineRun, sha: Optional[str], db: AsyncSession) -> None:
    """Point the run's completed tasks at the landing merge, so Gate 2
    (``dev → main``) carries them like the tasks of a goal."""
    if not sha:
        return
    from app.models.task import Task, TaskState

    rows = (
        await db.execute(
            select(Task).where(Task.pipeline_run_id == run.id, Task.state == TaskState.COMPLETED)
        )
    ).scalars().all()
    rows = [t for t in rows if t.stop_reason != "not_taken"]  # no work, no commit
    for t in rows:
        t.merge_commit = sha
        db.add(t)
    if rows:
        await db.flush()


# ---------------------------------------------------------------------------
# Final review
# ---------------------------------------------------------------------------


def _waiting_review(run: PipelineRun, review: dict) -> None:
    state = dict(run.state or {})
    state["review"] = review
    # R24: a run waiting for its review waits on a person.
    state["waiting_human"] = True
    run.state = state
    run.status = RUN_WAITING_REVIEW


async def open_run_review(run: PipelineRun, outcome: str, diff_stat: str, db: AsyncSession) -> None:
    """Park the run in ``waiting_review`` and run the full checks on its branch."""
    _waiting_review(run, {
        "stage": REVIEW_TESTING,
        "outcome": outcome,
        "opened_at": _now().isoformat(),
        "diff_stat": diff_stat[:8000],
        "ci_status": None,
    })
    db.add(run)
    await db.commit()
    start_review_checks(run.id)


def start_review_checks(run_id: UUID) -> None:
    """Run the review checks in the background (they may take minutes)."""
    live = _CHECKS.get(run_id)
    if live is not None and not live.done():
        return
    _CHECKS[run_id] = asyncio.create_task(_review_checks_bg(run_id))


async def _review_checks_bg(run_id: UUID) -> None:
    from sqlalchemy.orm import sessionmaker

    from app.db.session import engine

    try:
        async with sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as db:
            await finish_review_checks(run_id, db)
    except Exception:
        logger.exception("pipelines: review checks of run %s failed", run_id)
    finally:
        _CHECKS.pop(run_id, None)


async def _run_checks(run: PipelineRun, db: AsyncSession) -> tuple[Optional[str], list]:
    from app.core import workspaced_client as wsd
    from app.core.room_git_flow import _mask_check_run, _resolve_checks_env

    flow = await _flow(run, db)
    if flow.ci_provider == "none":
        return "passed", []
    try:
        check_env, check_secrets = await _resolve_checks_env(run.room_id, db, "full")
        result = await wsd.run_workspace_checks(
            str(run.room_id), scope="full", ref=run.run_branch, env=check_env or None,
        )
        result = _mask_check_run(result, check_secrets)
    except Exception as exc:
        logger.warning("pipelines: full checks did not run for run %s: %s", run.id, exc)
        return None, []
    if not result.get("ran"):
        return "passed", []  # no checks declared → green, the Gate 1 contract
    return ("passed" if result.get("passed") else "failed"), (result.get("results") or [])


async def finish_review_checks(run_id: UUID, db: AsyncSession) -> None:
    """Record the checks of an opened review and tell the room it is ready."""
    from app.core.events import emit_event

    run = await db.get(PipelineRun, run_id)
    if run is None or run.status != RUN_WAITING_REVIEW:
        return
    review = dict((run.state or {}).get("review") or {})
    if review.get("stage") != REVIEW_TESTING:
        return
    ci_status, ci_results = await _run_checks(run, db)
    await db.refresh(run)
    review = dict((run.state or {}).get("review") or {})
    if run.status != RUN_WAITING_REVIEW or review.get("stage") != REVIEW_TESTING:
        return
    review.update(stage=REVIEW_WAITING, ci_status=ci_status)
    _waiting_review(run, review)
    db.add(run)
    await db.commit()
    await _broadcast_updated(run, db)

    flow = await _flow(run, db)
    name = await _pdef_name(run, db)
    await emit_event(
        room_id=run.room_id,
        event_type=PIPELINE_RUN_REVIEW_OPENED,
        content=(
            f'Pipeline run "{name}" is done ({review.get("outcome")}) — review '
            f"{run.run_branch} and merge it into {flow.working_branch}?"
        ),
        db=db,
        metadata={
            "pipeline_id": str(run.def_id),
            "pipeline_run_id": str(run.id),
            "pipeline_name": name,
            "branch": run.run_branch,
            "target": flow.working_branch,
            "outcome": review.get("outcome"),
            "diff_stat": review.get("diff_stat") or "",
            "ci_status": ci_status,
            "ci_results": ci_results,
        },
    )


async def _wait_on_conflict(
    run: PipelineRun, outcome: str, diff_stat: str, db: AsyncSession,
) -> None:
    review = dict((run.state or {}).get("review") or {})
    review.update(
        stage=REVIEW_WAITING,
        outcome=outcome,
        conflict=True,
        diff_stat=diff_stat[:8000],
        opened_at=review.get("opened_at") or _now().isoformat(),
    )
    review.setdefault("ci_status", None)
    _waiting_review(run, review)
    db.add(run)
    await db.commit()
    await _broadcast_updated(run, db)


async def _broadcast_updated(run: PipelineRun, db: AsyncSession) -> None:
    from app.core.pipelines import report as preport

    await preport.broadcast_run(run, preport.PIPELINE_RUN_UPDATED, db)


def resume_review_checks(runs: list[PipelineRun]) -> None:
    """After a restart: re-run the checks of reviews that were still testing."""
    for run in runs:
        review = (run.state or {}).get("review") or {}
        if run.status == RUN_WAITING_REVIEW and review.get("stage") == REVIEW_TESTING:
            start_review_checks(run.id)


class ReviewError(ValueError):
    """The review cannot be resolved now; ``code`` names why."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        self.code = code
        self.extra = extra
        super().__init__(message)


async def resolve_run_review(
    run: PipelineRun, db: AsyncSession, *, decision: str, force: bool = False,
    note: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """Approve or reject a run waiting for its review.

    Returns ``(status, error)`` to finish the run with. Raises
    :class:`ReviewError` when it cannot be resolved (not waiting, checks still
    running or red without *force*, a merge conflict — the run keeps waiting).
    """
    if run.status != RUN_WAITING_REVIEW:
        raise ReviewError("not_waiting", f"the run is {run.status}, not waiting for a review")
    review = dict((run.state or {}).get("review") or {})
    outcome = review.get("outcome") or RUN_FAILED
    flow = await _flow(run, db)

    if decision == "reject":
        review.update(decision="reject", note=note)
        state = dict(run.state or {})
        state["review"] = review
        run.state = state
        _git_state(run, status=GIT_KEPT)
        db.add(run)
        await db.commit()
        reason = "The final review rejected the run; its branch was kept unmerged."
        return RUN_FAILED, reason + (f" {note}" if note else "")

    if decision != "approve":
        raise ReviewError("bad_decision", f"unknown decision {decision!r}")
    if review.get("stage") == REVIEW_TESTING and not force:
        raise ReviewError("checks_running", "the checks of this run are still running")
    if not review.get("conflict") and review.get("ci_status") != "passed" and not force:
        raise ReviewError("ci_not_passed", "the checks did not pass",
                          ci_status=review.get("ci_status"))

    result = await _merge_into_working(run, flow.working_branch, db)
    if result.get("conflict"):
        await _wait_on_conflict(run, outcome, review.get("diff_stat") or "", db)
        raise ReviewError("conflict", f"{run.run_branch} conflicts with {flow.working_branch}")
    if not result.get("ok"):
        raise ReviewError("merge_failed", result.get("error") or "merge failed")
    await db.refresh(run)
    review.update(decision="approve", conflict=False)
    state = dict(run.state or {})
    state["review"] = review
    run.state = state
    db.add(run)
    await db.commit()
    return outcome, None


__all__ = [
    "LANDED", "WAITING", "RETRY", "land_run", "keep_unlanded_branch",
    "open_run_review", "resolve_run_review", "merge_kept_branch", "resume_review_checks", "ReviewError",
    "PIPELINE_RUN_REVIEW_OPENED", "PIPELINE_RUN_MERGED",
]
