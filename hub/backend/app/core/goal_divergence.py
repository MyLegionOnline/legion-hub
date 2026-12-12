"""Divergence review for a goal branch.

internal design notes E3. ``goal/<id> → working branch``
used to stop at a bare ``GIT_CONFLICT`` ("resolve manually"): the review button
existed for task branches only, and ChatMaster opened home-made "Resolve merge
conflict: goal/…" tasks. Those carried the goal's ``goal_id``, so their base was
the very goal branch and they could not resolve a conflict with the working
branch by construction — each attempt left one more branch behind.

Now the conflicting merge parks the goal with ``divergence_state="detected"``
and the goal gets the same review and the same three outcomes as a task:

* ``take_branch`` — ``merge -X theirs goal → working branch``, then the goal is
  promoted (gate approved, task merges stamped, goal completed);
* ``rework`` — a goal-less task (its base is the working branch) merges the
  retired goal branch (backup tag) into its own branch and resolves the
  conflicts; the goal completes once that task lands;
* ``delete_branch`` — what a hand delete of the goal branch does (E1 cascade).

The analysis reuses ``divergence_review`` (digest, ChatMaster JSON turn,
fallbacks); only the subject, the base and the rework differ.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.core import workspaced_client as wsd
from app.core.divergence_review import (
    DECISIONS,
    DivergenceReviewError,
    _ANALYSIS_SCHEMA,
    _clip,
    _redundant_analysis,
    analyse_with_chatmaster,
    CHECKS_SYSTEM_PROMPT,
    build_review_digest,
    checks_fallback_analysis,
    checks_failure_block,
    checks_rework_brief,
    degraded_report_facts,
    fallback_report_facts,
    review_report_summary,
)
from app.core.events import emit_event
from app.models.goal import RoomGoal
from app.models.task import DispatchStatus, Task, TaskState

logger = logging.getLogger(__name__)

OPEN_GOAL_DIVERGENCE = ("detected", "reviewing", "reviewed")

# Goals whose forced review turn is running in this process (mirrors
# ``api.v1.tasks._divergence_reviews_in_flight``).
goal_reviews_in_flight: set[UUID] = set()

_RUNNING = {TaskState.IN_PROGRESS, TaskState.PAUSING, TaskState.RESUMING}
_TERMINAL = {TaskState.COMPLETED, TaskState.CANCELLED, TaskState.CONTINUED, TaskState.SKIPPED}


def _rid(room_id: "UUID | str") -> UUID:
    return room_id if isinstance(room_id, UUID) else UUID(str(room_id))


def _task_state(task: Task) -> TaskState | None:
    s = task.state
    if isinstance(s, TaskState):
        return s
    try:
        return TaskState(str(s))
    except ValueError:
        return None


# ── Analysis prompt ─────────────────────────────────────────────────────────

_GOAL_ANALYSIS_SCHEMA: dict[str, Any] = copy.deepcopy(_ANALYSIS_SCHEMA)
_GOAL_ANALYSIS_SCHEMA["properties"].update({
    "summary": {
        "type": "string",
        "description": "1-2 sentences: why the goal branch does not merge into the working branch.",
    },
    "branch_side": {
        "type": "string",
        "description": "What the goal branch (all the goal's tasks) did after the fork.",
    },
    "base_side": {
        "type": "string",
        "description": "What arrived in the working branch after the fork and why it overlaps.",
    },
    "rework_consequence": {
        "type": "string",
        "description": (
            "What the merge task must keep from both sides; the goal completes once that task lands."
        ),
    },
    "rework_brief": {
        "type": "string",
        "description": (
            "A self-contained brief for the agent of the merge task: for each conflicting file, "
            "which side to keep or how to combine both, what must keep working on both sides, "
            "which checks to run after the merge. Name exact paths from the workspace root."
        ),
    },
})

_GOAL_SYSTEM_PROMPT = (
    "You are ChatMaster. A goal branch — the merged work of all the goal's tasks — does not merge "
    "into the room's working branch: a 3-way merge failed because of overlapping edits. Analyze the "
    "divergence data package and explain in plain language: what the goal branch did, what arrived "
    "in the working branch meanwhile, where and why the conflict is. Then for each of the three "
    "resolution options state the concrete consequence: take_branch — merge the goal branch and "
    "take its version of every conflicting hunk (the working branch loses its side of the overlap); "
    "rework — a separate task cut from the working branch merges the goal branch into its own "
    "branch, resolves the conflicts by hand and lands through the usual review, then the goal "
    "completes; delete_branch — drop the goal branch (a backup tag stays). Give a recommendation. "
    "If you recommend rework, rework_brief must say per conflicting file how to resolve it. "
    "Write in the user's language, to the point, no filler. Return strictly the structured_output structure."
)


def _fallback_goal_analysis(report: dict) -> dict:
    overlap = report.get("overlap_files") or report.get("conflict_files") or []
    base = report.get("base") or "the working branch"
    return {
        **fallback_report_facts(report, branch_label="the goal branch", base_label=base),
        "summary": (
            f"The goal branch and {base} edit the same files "
            f"({', '.join(overlap) or 'see below'}) and do not merge automatically."
        ),
        "recommendation": "rework",
        "recommendation_reason": (
            "Automatic analysis is unavailable — a merge task that resolves the conflicts by hand "
            "is safer than overwriting the working branch."
        ),
        "take_branch_consequence": (
            f"{base} loses its changes in {', '.join(overlap) or 'the overlapping files'}: "
            "the goal branch version wins every conflicting hunk."
        ),
        "rework_consequence": (
            f"A task cut from {base} merges the goal branch and resolves the conflicts; "
            "the goal completes once it lands."
        ),
        "delete_branch_consequence": (
            f"The goal's work ({len(report.get('branch_commits') or [])} commits) goes to a backup tag "
            "and out of active development."
        ),
        "rework_brief": (
            f"Resolve the conflicts in {', '.join(overlap) or 'the conflicting files'} so that both the "
            f"goal's changes and the current {base} keep working; run the project's checks after the merge."
        ),
    }


def _degraded_goal_analysis(reason: str, branch: str | None, base: str | None) -> dict:
    return {
        **degraded_report_facts(
            reason, branch_side="Details unavailable — open the Git panel diff of the goal branch.",
        ),
        "summary": (
            f"Could not assemble a detailed divergence analysis ({reason}). Goal branch {branch or '?'} "
            f"still does not merge into {base or 'the working branch'}. Choose an action below."
        ),
        "recommendation": "rework",
        "recommendation_reason": "Without a detailed analysis a merge task is the safest option.",
        "take_branch_consequence": "The working branch's changes in overlapping files will be replaced by the goal branch version.",
        "rework_consequence": "A task cut from the working branch merges the goal branch and resolves the conflicts.",
        "delete_branch_consequence": "The goal's work goes to a backup tag and out of active development.",
        "rework_brief": (
            f"Merge the goal branch into your task branch and resolve every conflict so that both the goal's "
            f"changes and the current {base or 'working branch'} keep working."
        ),
    }


async def build_goal_divergence_context(room_id: "UUID | str", goal: RoomGoal, db: AsyncSession) -> dict:
    """The workspaced divergence report of ``goal/<id>`` against the working branch."""
    from app.core.room_git_flow import _working_branch

    branch = goal.branch_name
    if not branch:
        raise DivergenceReviewError("the goal has no branch")
    base = await _working_branch(room_id, db)
    report = await wsd.git_divergence_workspace(str(room_id), branch, base)
    if not report.get("ok"):
        raise DivergenceReviewError(report.get("error") or "divergence report failed")
    context = [f"Goal: {goal.title}"]
    if (goal.description or "").strip():
        context.append(f"Goal description: {_clip(goal.description, 2000)}")
    digest = build_review_digest(report, branch_label="goal branch", base_label="working branch", context=context)
    from app.core.merge_checks import KIND_CHECKS_FAILED, is_checks_failed, latest_checks_failure

    if not is_checks_failed(goal):
        return {"branch": branch, "base": base, "report": report, "digest": digest, "kind": "conflict"}
    # E6: no textual conflict — the full checks fail on working branch + goal.
    ev = await latest_checks_failure(db, goal_id=goal.id)
    checks = (ev.event_metadata or {}) if ev else None
    digest = "\n".join([digest, *checks_failure_block(checks)])
    return {"branch": branch, "base": base, "report": report, "digest": digest,
            "kind": KIND_CHECKS_FAILED, "checks": checks}


async def _analyse_goal(room, ctx: dict, db: AsyncSession) -> dict:
    if (ctx.get("report") or {}).get("redundant"):
        return _redundant_analysis(ctx.get("base"), ctx.get("branch"))
    if ctx.get("kind") == "checks_failed":
        return await analyse_with_chatmaster(
            room, db, digest=ctx["digest"], prompt=CHECKS_SYSTEM_PROMPT, schema=_GOAL_ANALYSIS_SCHEMA,
            default_decision="rework",
            fallback=lambda: checks_fallback_analysis(
                ctx.get("checks"), branch=ctx.get("branch"), base=ctx.get("base"), report=ctx["report"],
            ),
        )
    return await analyse_with_chatmaster(
        room, db, digest=ctx["digest"], prompt=_GOAL_SYSTEM_PROMPT, schema=_GOAL_ANALYSIS_SCHEMA,
        default_decision="rework", fallback=lambda: _fallback_goal_analysis(ctx["report"]),
    )


def _meta(goal: RoomGoal, **extra: Any) -> dict:
    return {"subject": "goal", "goal_id": str(goal.id), "goal_title": goal.title, **extra}


# ── Run the review ─────────────────────────────────────────────────────────

async def run_goal_divergence_review(room_id: "UUID | str", goal_id: "UUID | str", db: AsyncSession) -> RoomGoal:
    """Analyse the goal → working branch conflict and emit ``DIVERGENCE_REVIEW``
    (``subject: "goal"``). Like the task review, any failure still yields a
    (degraded) card and ``divergence_state`` lands on ``reviewed``."""
    from app.core.room_git_flow import _load_room

    rid = _rid(room_id)
    goal = (await db.execute(select(RoomGoal).where(RoomGoal.id == goal_id))).scalars().first()
    if goal is None:
        raise DivergenceReviewError("goal not found")

    goal.divergence_state = "reviewing"
    db.add(goal)
    await db.commit()

    branch = goal.branch_name
    base = None
    report_summary: dict = {}

    async def _do_analysis() -> tuple[dict, dict, str | None, str | None]:
        room = await _load_room(rid, db)
        ctx = await build_goal_divergence_context(rid, goal, db)
        return (
            await _analyse_goal(room, ctx, db),
            review_report_summary(ctx["report"]),
            ctx["branch"], ctx["base"],
        )

    try:
        analysis, report_summary, branch, base = await asyncio.wait_for(_do_analysis(), timeout=180.0)
    except Exception as exc:  # noqa: BLE001 — a card must always follow the request
        logger.exception("goal_divergence: analysis failed for goal %s", goal_id)
        reason = "the analysis timed out" if isinstance(exc, asyncio.TimeoutError) else str(exc)[:200]
        analysis = _degraded_goal_analysis(reason, branch, base)

    goal.divergence_state = "reviewed"
    db.add(goal)
    await db.flush()

    safe_meta = json.loads(json.dumps(
        _meta(goal, branch=branch, base=base, analysis=analysis, report=report_summary,
              kind=getattr(goal, "divergence_kind", None) or "conflict"),
        default=str,
    ))
    await emit_event(
        room_id=rid,
        event_type="DIVERGENCE_REVIEW",
        content=analysis.get("summary") or "The goal branch divergence analysis is ready",
        db=db,
        metadata=safe_meta,
    )
    await db.commit()
    await db.refresh(goal)
    return goal


async def latest_goal_review(goal_id: "UUID | str", db: AsyncSession):
    """The most recent ``DIVERGENCE_REVIEW`` message of the goal, or ``None``."""
    from app.models.message import Message

    meta = Message.event_metadata
    return (await db.execute(
        select(Message)
        .where(Message.event_type == "DIVERGENCE_REVIEW", meta["goal_id"].as_string() == str(goal_id))
        .order_by(Message.timestamp.desc())
        .limit(1)
    )).scalars().first()


# ── Discard the goal branch (shared with the Git panel delete) ──────────────

async def discard_goal_branch(
    room_id: "UUID | str", goal: RoomGoal, db: AsyncSession, *,
    working_branch: str, live_branches: "set[str] | frozenset[str]" = frozenset(),
) -> dict[str, Any]:
    """Tag-backup and delete ``goal.branch_name`` together with the goal's task
    branches already in it (E1, R1), in one workspaced call under one lock.

    On success the deleted tasks are closed (``resolved``, ``CANCELLED`` unless
    terminal), a pending goal gate is rejected and ``goal.branch_name`` cleared.
    Returns ``{ok, busy, deleted, backup_ref, stderr, cascade_deleted,
    cascade_backups}``; workspaced errors propagate to the caller.
    """
    branch = goal.branch_name
    goal_tasks: list[Task] = list((await db.execute(
        select(Task).where(
            Task.room_id == _rid(room_id),
            Task.goal_id == goal.id,
            Task.branch_name.isnot(None),
        )
    )).scalars().all())
    cascade_tasks = {
        t.branch_name: t for t in goal_tasks
        if t.branch_name
        and t.branch_name != branch
        and t.branch_name not in live_branches
        and _task_state(t) not in _RUNNING
        # a branch held by a task tree cannot be deleted; it stays and rebases
        and not getattr(t, "worktree", None)
    }

    multi = await wsd.git_discard_branches_workspace(
        str(room_id), [branch, *cascade_tasks],
        only_if_ancestor_of=branch, working_branch=working_branch,
    )
    all_backups = dict(multi.get("backup_refs") or {})
    gone = list(multi.get("deleted") or [])
    cascade_deleted = [n for n in gone if n != branch]
    res: dict[str, Any] = {
        "ok": multi.get("ok", False) or branch in gone,
        "busy": multi.get("busy", False),
        "deleted": branch in gone,
        "backup_ref": all_backups.get(branch),
        "stderr": multi.get("stderr") or ("" if branch in gone else "branch does not exist"),
        "cascade_deleted": cascade_deleted,
        "cascade_backups": {n: r for n, r in all_backups.items() if n in cascade_deleted},
    }
    if res["busy"] or not res["ok"]:
        return res

    for name in cascade_deleted:
        t = cascade_tasks.get(name)
        if t is None:
            continue
        if _task_state(t) not in _TERMINAL:
            t.state = TaskState.CANCELLED
        t.divergence_state = "resolved"
        db.add(t)

    if goal.review_state in ("testing", "waiting_review"):
        # The gate card would otherwise offer "Merge" on a branch that is gone.
        goal.review_state = "rejected"
    # E1: the goal forgets the branch; its remaining tasks take the working
    # branch as their base and an active goal gets a fresh branch for new work.
    goal.branch_name = None
    db.add(goal)
    await db.flush()
    return res


async def _live_session_branches(rid: UUID, db: AsyncSession) -> set[str]:
    from app.core.room_git_flow import session_branch_name
    from app.models.session.base import Session as SessionRow

    rows = (await db.execute(
        select(SessionRow).where(SessionRow.room_id == rid, SessionRow.closed_at.is_(None))
    )).scalars().all()
    return {session_branch_name(s.id) for s in rows}


# ── Resolve the review ─────────────────────────────────────────────────────

async def _emit_resolved(rid: UUID, goal: RoomGoal, decision: str, detail: str, db: AsyncSession, **meta) -> None:
    await emit_event(
        room_id=rid,
        event_type="DIVERGENCE_RESOLVED",
        content=detail,
        db=db,
        metadata=_meta(goal, decision=decision, detail=detail, **meta),
    )


async def _rework_agent_id(goal: RoomGoal, db: AsyncSession) -> UUID | None:
    """The agent of the goal's latest assigned task — it knows the goal's code."""
    return (await db.execute(
        select(Task.assigned_agent_id)
        .where(Task.goal_id == goal.id, Task.assigned_agent_id.isnot(None))
        .order_by(Task.updated_at.desc())
        .limit(1)
    )).scalars().first()


def rework_description(
    *, goal_title: str, branch: str, backup_ref: str, base: str, brief: str, note: str | None,
) -> str:
    parts = [brief.strip()]
    if note and note.strip():
        parts.append(f"User comment: {note.strip()}")
    parts.append(
        "## How to do it\n"
        f"1. You work in your own task branch, cut from {base}.\n"
        f"2. Merge the goal's work into it: `git merge {backup_ref}` — the tip of the retired goal "
        f"branch {branch} (kept as a backup tag).\n"
        "3. Resolve every conflict so that both the goal's changes and the current "
        f"{base} keep working; run the project's checks (build, tests) after the merge.\n"
        "4. Commit the merge in your task branch. Do not check out or commit to "
        f"{base} or any other branch: Legion merges your task branch into {base} once the task is "
        f"done, and the goal '{goal_title}' completes with it."
    )
    return "\n\n".join(parts)


async def resolve_goal_divergence(
    room_id: "UUID | str", goal: RoomGoal, db: AsyncSession, decision: str, note: str | None = None,
) -> dict:
    """Execute the user's choice for a goal. Returns ``{ok, decision, detail, ...}``."""
    from app.core.room_git_flow import _working_branch

    if decision not in DECISIONS:
        return {"ok": False, "detail": f"unknown decision {decision!r}"}
    rid = _rid(room_id)
    branch = goal.branch_name
    if not branch:
        return {"ok": False, "detail": "the goal has no branch"}
    base = await _working_branch(rid, db)

    if decision in ("take_branch", "rework"):
        try:
            fresh = await wsd.git_divergence_workspace(str(rid), branch, base)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": f"could not re-check the divergence: {exc}"}
        if not fresh.get("ok"):
            return {"ok": False, "detail": fresh.get("error") or "the divergence cannot be read"}

    if decision == "take_branch":
        return await _take_branch(rid, goal, branch, base, db)
    if decision == "delete_branch":
        return await _delete_branch(rid, goal, branch, base, db)
    return await _rework(rid, goal, branch, base, note, db)


async def _take_branch(rid: UUID, goal: RoomGoal, branch: str, base: str, db: AsyncSession) -> dict:
    from app.core.merge_checks import is_checks_failed, merge_with_checks
    from app.core.room_git_flow import finish_goal_promotion, keep_live_head

    # E6: ``-X theirs`` over a conflict still has to pass the full checks on the
    # result; a goal parked because those checks failed is merged without them.
    forced = is_checks_failed(goal)
    async with keep_live_head(rid, db, merged_branch=branch):
        merge = await merge_with_checks(
            rid, db, branch=branch, target=base, strategy="theirs", scope="full",
            message=f"divergence: take {branch} over {base} — {goal.title}",
            goal=goal, force=forced, working_branch=base,
        )
    if merge.get("busy"):
        return {"ok": False, "detail": "the working tree is busy, try again"}
    if merge.get("checks_failed"):
        await db.commit()
        return {
            "ok": False,
            "detail": "the checks fail on the merged result — nothing was merged; "
            "run the divergence review again to see the failure",
        }
    if merge.get("conflict") or not merge.get("ok"):
        return {"ok": False, "detail": merge.get("stderr") or "the merge failed (modify/delete?)"}

    sha = merge.get("sha")
    goal.divergence_state = "resolved"
    db.add(goal)
    await db.flush()
    await _emit_resolved(
        rid, goal, "take_branch",
        f"The version of goal branch {branch} was accepted into {base} in full"
        + (" without the checks on the merge result." if forced else "."),
        db, branch=branch, target=base, merge_commit=sha, merge_checks=merge.get("merge_checks"),
    )
    await db.commit()
    await finish_goal_promotion(
        rid, goal, db, rid=rid, sha=sha, working_branch=base,
        log_prefix="goal_divergence/take_branch", via="divergence_take_branch",
        merge_checks=merge.get("merge_checks"),
    )
    await db.commit()
    return {"ok": True, "decision": "take_branch", "detail": "merged", "merge_commit": sha}


async def _delete_branch(rid: UUID, goal: RoomGoal, branch: str, base: str, db: AsyncSession) -> dict:
    try:
        res = await discard_goal_branch(
            rid, goal, db, working_branch=base, live_branches=await _live_session_branches(rid, db),
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"could not delete the branch: {exc}"}
    if res.get("busy"):
        return {"ok": False, "detail": "the working tree is busy, try again"}
    if not res.get("ok"):
        return {"ok": False, "detail": res.get("stderr") or "the deletion failed"}

    goal.divergence_state = "resolved"
    db.add(goal)
    await db.flush()
    cascade = res.get("cascade_deleted") or []
    await _emit_resolved(
        rid, goal, "delete_branch",
        f"Goal branch {branch} deleted (backup: {res.get('backup_ref')})"
        + (f" with its merged task branches: {', '.join(cascade)}" if cascade else "")
        + ".",
        db, branch=branch, backup_ref=res.get("backup_ref"),
        cascade_deleted=cascade, cascade_backup_refs=res.get("cascade_backups") or {},
    )
    await db.commit()

    from app.core.branch_reconcile import reconcile_after_git_change

    await reconcile_after_git_change(rid, db)
    return {"ok": True, "decision": "delete_branch", "detail": "deleted", "backup_ref": res.get("backup_ref")}


async def _rework(
    rid: UUID, goal: RoomGoal, branch: str, base: str, note: str | None, db: AsyncSession,
) -> dict:
    from app.core.proxy_session import TaskDispatchPreflightError, request_task_dispatch

    agent_id = await _rework_agent_id(goal, db)
    if agent_id is None:
        return {"ok": False, "detail": "the goal has no task with an assignee — nobody to hand the merge to"}

    ev = await latest_goal_review(goal.id, db)
    analysis = (ev.event_metadata or {}).get("analysis", {}) if ev else {}
    brief = analysis.get("rework_brief")
    if not brief and getattr(goal, "divergence_kind", None) == "checks_failed":
        from app.core.merge_checks import latest_checks_failure

        failure = await latest_checks_failure(db, goal_id=goal.id)
        brief = checks_rework_brief(
            (failure.event_metadata or {}) if failure else None, branch=branch, base=base,
        )
    brief = brief or _fallback_goal_analysis({"base": base})["rework_brief"]

    # Retire the goal branch first: its tip lives on in the backup tag the new
    # task merges, and nothing else keeps pointing at a branch that is going away.
    try:
        res = await discard_goal_branch(
            rid, goal, db, working_branch=base, live_branches=await _live_session_branches(rid, db),
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"could not retire the goal branch: {exc}"}
    if res.get("busy"):
        return {"ok": False, "detail": "the working tree is busy, try again"}
    backup_ref = res.get("backup_ref")
    if not res.get("ok") or not backup_ref:
        return {"ok": False, "detail": res.get("stderr") or "the goal branch could not be retired"}

    rework = Task(
        room_id=rid,
        goal_id=None,  # base = the working branch, not the goal branch it must merge
        title=f"Merge goal into {base}: {goal.title}"[:200],
        description=rework_description(
            goal_title=goal.title, branch=branch, backup_ref=backup_ref, base=base, brief=brief, note=note,
        ),
        state=TaskState.ASSIGNED,
        dispatch_status=DispatchStatus.READY,
        assigned_agent_id=agent_id,
        created_by_agent_id=agent_id,
    )
    db.add(rework)
    await db.flush()

    goal.divergence_state = "resolved"
    goal.divergence_rework_task_id = rework.id
    # The gate went with the branch; the goal now waits for the merge task.
    goal.review_state = None
    db.add(goal)
    await db.flush()

    await emit_event(
        room_id=rid, event_type="TASK_CREATED",
        content=f"Goal merge task: {rework.title}",
        db=db, task_id=rework.id,
        metadata={"task_title": rework.title, "task_state": rework.state.value,
                  "origin_divergence_goal_id": str(goal.id)},
    )
    await _emit_resolved(
        rid, goal, "rework",
        f"A merge task was created — '{rework.title}'. Goal branch {branch} was moved to backup tag "
        f"{backup_ref}; the goal completes once the task lands in {base}.",
        db, branch=branch, backup_ref=backup_ref, rework_task_id=str(rework.id),
    )
    await db.commit()
    await db.refresh(rework)

    try:
        outcome = await request_task_dispatch(rework, rid, db, source="divergence_rework")
        await db.commit()
    except TaskDispatchPreflightError as exc:
        logger.warning("goal_divergence: merge task dispatch preflight failed: %s", exc)
        outcome = f"not_dispatched: {exc}"

    return {"ok": True, "decision": "rework", "detail": "rework_task_created",
            "rework_task_id": str(rework.id), "dispatch": str(outcome)}
