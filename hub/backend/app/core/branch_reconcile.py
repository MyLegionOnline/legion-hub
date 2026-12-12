"""Live divergence reconciliation.

internal design notes E2. ``divergence_state`` lives in the
DB, while what it describes lives in git: a branch flagged as diverged may since
have been merged by hand (an agent, a person, another task), deleted, or
become cleanly mergeable because its base moved. Nothing re-read git, so the
yellow badge and the "Divergence review" button stayed on branches that were
long fine, and ``reviewing`` could stick forever.

``reconcile_divergence`` re-reads git for every task with an open divergence:

* the branch is already in its base (``merged``) → ``resolved``, the task
  ``COMPLETED`` when it was waiting/blocked/failed, ``DIVERGENCE_RESOLVED``
  with ``via: "reconciled"``, and the goal completion check;
* the branch is gone → ``resolved``, the task ``CANCELLED`` unless terminal;
* ``git merge-tree`` is clean now → ``divergence_state`` back to ``NULL`` (the
  ordinary merge button returns);
* ``reviewing`` with no review in flight for 10 minutes → ``detected``;
* a ``checks_failed`` divergence (E6: the branch merges, the checks fail on
  the result) is not cleared by a clean ``merge-tree`` — only once the branch
  or its base has moved since the failure (the next merge checks again).

The same pass covers goals (E3): a goal branch already in the working branch
promotes the goal, a gone branch closes the divergence, a clean ``merge-tree``
clears it, and a goal whose "rework" merge task has landed completes.

Called after every merge and branch deletion (``reconcile_after_git_change``,
best effort) and, throttled, from ``GET git/state`` (``reconcile_from_state``,
R2): at most once per 30 s per room, under a per-room lock, and in ``light``
mode — it only marks tasks there and leaves goal completion to a background
task with its own session.

``dry_run`` (E8, "Repair branches" report only) makes the same decisions from
git and returns the same ids, but writes nothing: no state change, no event,
no commit, no goal promotion.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy.future import select

from app.core import workspaced_client as wsd
from app.core.events import emit_event
from app.models.task import Task, TaskState

logger = logging.getLogger(__name__)

OPEN_DIVERGENCE_STATES = ("detected", "reviewing", "reviewed")
REVIEWING_STALE_AFTER = timedelta(minutes=10)
STATE_RECONCILE_INTERVAL_S = 30.0

_TERMINAL = {TaskState.COMPLETED, TaskState.CANCELLED, TaskState.CONTINUED, TaskState.SKIPPED}
# An agent is writing onto the branch right now: its state is not ours to judge.
_RUNNING = {TaskState.IN_PROGRESS, TaskState.PAUSING, TaskState.RESUMING}
_COMPLETE_ON_MERGE = {TaskState.WAITING_REVIEW, TaskState.BLOCKED, TaskState.FAILED}

_room_locks: dict[UUID, asyncio.Lock] = {}
_room_last_run: dict[UUID, float] = {}


def _rid(room_id: "UUID | str") -> UUID:
    return room_id if isinstance(room_id, UUID) else UUID(str(room_id))


def _state(task: Task) -> TaskState | None:
    s = task.state
    if isinstance(s, TaskState):
        return s
    try:
        return TaskState(str(s))
    except ValueError:
        return None


def _room_lock(rid: UUID) -> asyncio.Lock:
    lock = _room_locks.get(rid)
    if lock is None:
        lock = _room_locks[rid] = asyncio.Lock()
    return lock


def _review_in_flight(task_id: UUID) -> bool:
    try:
        from app.api.v1.tasks import _divergence_reviews_in_flight
    except Exception:  # noqa: BLE001 — the API module may be unavailable (tests, workers)
        return False
    return task_id in _divergence_reviews_in_flight


async def _review_started_recently(task: Task, db) -> bool:
    """A ``DIVERGENCE_REVIEW_STARTED`` for the task within the stale window."""
    from app.models.message import Message

    started = (await db.execute(
        select(Message.timestamp)
        .where(Message.task_id == task.id, Message.event_type == "DIVERGENCE_REVIEW_STARTED")
        .order_by(Message.timestamp.desc())
        .limit(1)
    )).scalars().first()
    if not isinstance(started, datetime):
        return False
    if started.tzinfo is not None:
        started = started.astimezone(timezone.utc).replace(tzinfo=None)
    return datetime.utcnow() - started < REVIEWING_STALE_AFTER


async def _emit(rid: UUID, task: Task, db, *, decision: str, detail: str, **meta: Any) -> None:
    await emit_event(
        room_id=rid,
        event_type="DIVERGENCE_RESOLVED",
        content=detail,
        db=db,
        task_id=task.id,
        metadata={
            "task_id": str(task.id), "decision": decision, "via": "reconciled",
            "detail": detail, **meta,
        },
    )


async def _complete_goals_inline(rid: UUID, goal_ids: set, db) -> None:
    from app.core.goal_progress import maybe_complete_goal

    for gid in goal_ids:
        try:
            await maybe_complete_goal(gid, rid, db)
        except Exception as exc:  # noqa: BLE001 — the reconciliation itself is done
            logger.warning("branch_reconcile: goal %s completion check failed: %s", gid, exc)


def _complete_goals_in_background(rid: UUID, goal_ids: set) -> None:
    async def _bg() -> None:
        try:
            from sqlalchemy.ext.asyncio import AsyncSession
            from sqlalchemy.orm import sessionmaker

            from app.db.session import engine

            maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            async with maker() as bg_db:
                await _complete_goals_inline(rid, goal_ids, bg_db)
                await bg_db.commit()
        except Exception:  # noqa: BLE001
            logger.exception("branch_reconcile: background goal completion failed in room %s", rid)

    asyncio.create_task(_bg())


async def _checks_tips_moved(db, shas: dict[str, str], branch: str, base: str | None, *,
                             task_id=None, goal_id=None) -> bool:
    """E6: the branch or its base is not where it was when the checks failed."""
    from app.core.merge_checks import latest_checks_failure

    if not base or not shas.get(branch) or not shas.get(base):
        return False
    ev = await latest_checks_failure(db, task_id=task_id, goal_id=goal_id)
    tips = ((ev.event_metadata or {}) if ev else {}).get("tips")
    if not tips or len(tips) != 2:
        return False
    return [shas[base], shas[branch]] != list(tips)


def _clear_kind(subject) -> None:
    subject.divergence_kind = None


async def reconcile_divergence(
    room_id: "UUID | str", db, *, light: bool = False, dry_run: bool = False,
) -> dict[str, list[str]]:
    """Bring ``divergence_state`` of the room's tasks and goals in line with git.

    Returns the task ids per outcome (``merged``, ``gone``, ``cleared``,
    ``unstuck``) and the goal ids (``goals_*``). Commits when anything changed.
    Leaves everything as it is when workspaced cannot list the branches: no
    answer is not "branch gone". ``dry_run`` returns the same ids and changes
    nothing.
    """
    rid = _rid(room_id)
    out = await _reconcile_tasks(rid, db, light=light, dry_run=dry_run)
    out.update(await _reconcile_goals(rid, db, light=light, dry_run=dry_run))
    return out


async def _reconcile_tasks(rid: UUID, db, *, light: bool, dry_run: bool = False) -> dict[str, list[str]]:
    from app.core.room_git_flow import resolve_task_base

    out: dict[str, list[str]] = {"merged": [], "gone": [], "cleared": [], "unstuck": []}

    tasks: list[Task] = list((await db.execute(
        select(Task).where(
            Task.room_id == rid,
            Task.branch_name.isnot(None),
            Task.divergence_state.in_(OPEN_DIVERGENCE_STATES),
        )
    )).scalars().all())
    tasks = [t for t in tasks if _state(t) not in _RUNNING]
    if not tasks:
        return out

    listing = await wsd.list_workspace_branches(str(rid), {})
    existing = {b["name"] for b in listing if b.get("name")}
    if not existing:
        return out
    shas = {b["name"]: b.get("sha") for b in listing if b.get("name")}

    bases: dict[str, str] = {}
    for t in tasks:
        if t.branch_name in existing:
            bases[t.branch_name] = await resolve_task_base(rid, t, db, existing_branches=existing)
    info: dict[str, dict] = {}
    if bases:
        info = {b["name"]: b for b in await wsd.list_workspace_branches(str(rid), bases)}

    goals_to_check: set = set()
    changed = False
    for t in tasks:
        branch = t.branch_name
        state = _state(t)

        if branch not in existing:
            out["gone"].append(str(t.id))
            if dry_run:
                continue
            t.divergence_state = "resolved"
            if state not in _TERMINAL:
                t.state = TaskState.CANCELLED
            db.add(t)
            await db.flush()
            await _emit(
                rid, t, db, decision="branch_gone", branch=branch,
                detail=f"Branch {branch} no longer exists — the divergence is closed.",
            )
            if t.goal_id:
                goals_to_check.add(t.goal_id)
            changed = True
            continue

        base = bases.get(branch)
        if info.get(branch, {}).get("merged") is True:
            out["merged"].append(str(t.id))
            if dry_run:
                continue
            t.divergence_state = "resolved"
            if state in _COMPLETE_ON_MERGE:
                t.state = TaskState.COMPLETED
            db.add(t)
            await db.flush()
            await _emit(
                rid, t, db, decision="merged", branch=branch, target=base,
                detail=f"Branch {branch} is already in {base} — the divergence is closed.",
            )
            if t.goal_id:
                goals_to_check.add(t.goal_id)
            changed = True
            continue

        if t.divergence_state == "reviewing":
            if _review_in_flight(t.id) or await _review_started_recently(t, db):
                continue
            out["unstuck"].append(str(t.id))
            if not dry_run:
                t.divergence_state = "detected"
                db.add(t)
                await db.flush()
                changed = True
            # fall through: the conflict may be gone as well

        if not base:
            continue
        if getattr(t, "divergence_kind", None) == "checks_failed":
            if await _checks_tips_moved(db, shas, branch, base, task_id=t.id):
                out["cleared"].append(str(t.id))
                if dry_run:
                    continue
                t.divergence_state = None
                _clear_kind(t)
                db.add(t)
                await db.flush()
                await _emit(
                    rid, t, db, decision="cleared", branch=branch, target=base,
                    detail=f"Branch {branch} or {base} moved since the checks failed — merge it "
                    "again to run the checks on the new result.",
                )
                changed = True
            continue
        report = await wsd.git_divergence_workspace(str(rid), branch, base)
        if report.get("ok") and report.get("conflict") is False:
            out["cleared"].append(str(t.id))
            if dry_run:
                continue
            t.divergence_state = None
            _clear_kind(t)
            db.add(t)
            await db.flush()
            await _emit(
                rid, t, db, decision="cleared", branch=branch, target=base,
                detail=f"Branch {branch} merges cleanly into {base} now — merge it as usual.",
            )
            changed = True

    if changed:
        await db.commit()
    if goals_to_check:
        if light:
            _complete_goals_in_background(rid, goals_to_check)
        else:
            await _complete_goals_inline(rid, goals_to_check, db)
            await db.commit()
    if changed:
        logger.info("branch_reconcile: room %s %s", rid, {k: len(v) for k, v in out.items() if v})
    return out


# ── Goals (E3) ───────────────────────────────────────────────────────────────

def _goal_review_in_flight(goal_id: UUID) -> bool:
    from app.core.goal_divergence import goal_reviews_in_flight

    return goal_id in goal_reviews_in_flight


async def _goal_review_started_recently(goal, db) -> bool:
    from app.models.message import Message

    meta = Message.event_metadata
    started = (await db.execute(
        select(Message.timestamp)
        .where(
            Message.event_type == "DIVERGENCE_REVIEW_STARTED",
            meta["goal_id"].as_string() == str(goal.id),
        )
        .order_by(Message.timestamp.desc())
        .limit(1)
    )).scalars().first()
    if not isinstance(started, datetime):
        return False
    if started.tzinfo is not None:
        started = started.astimezone(timezone.utc).replace(tzinfo=None)
    return datetime.utcnow() - started < REVIEWING_STALE_AFTER


async def _emit_goal(rid: UUID, goal, db, *, decision: str, detail: str, **meta: Any) -> None:
    await emit_event(
        room_id=rid,
        event_type="DIVERGENCE_RESOLVED",
        content=detail,
        db=db,
        metadata={
            "subject": "goal", "goal_id": str(goal.id), "goal_title": goal.title,
            "decision": decision, "via": "reconciled", "detail": detail, **meta,
        },
    )


def _goal_done(goal) -> bool:
    status = getattr(goal.status, "value", goal.status)
    return str(status) == "completed" and goal.review_state == "approved"


async def _promote_goals_inline(rid: UUID, promotions: list[tuple[Any, str | None, str]], db) -> None:
    from app.core.room_git_flow import _working_branch, finish_goal_promotion

    working = await _working_branch(rid, db)
    for goal, sha, via in promotions:
        try:
            await finish_goal_promotion(
                rid, goal, db, rid=rid, sha=sha, working_branch=working,
                log_prefix="branch_reconcile", via=via, reconcile=False,
            )
        except Exception as exc:  # noqa: BLE001 — the reconciliation itself is done
            logger.warning("branch_reconcile: goal %s not promoted: %s", goal.id, exc)


def _promote_goals_in_background(rid: UUID, promotions: list[tuple[Any, str | None, str]]) -> None:
    plan = [(goal.id, sha, via) for goal, sha, via in promotions]

    async def _bg() -> None:
        try:
            from sqlalchemy.ext.asyncio import AsyncSession
            from sqlalchemy.orm import sessionmaker

            from app.db.session import engine
            from app.models.goal import RoomGoal

            maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            async with maker() as bg_db:
                loaded = []
                for gid, sha, via in plan:
                    goal = await bg_db.get(RoomGoal, gid)
                    if goal is not None:
                        loaded.append((goal, sha, via))
                await _promote_goals_inline(rid, loaded, bg_db)
                await bg_db.commit()
        except Exception:  # noqa: BLE001
            logger.exception("branch_reconcile: background goal promotion failed in room %s", rid)

    asyncio.create_task(_bg())


async def _reconcile_goals(rid: UUID, db, *, light: bool, dry_run: bool = False) -> dict[str, list[str]]:
    """Goals with an open divergence, and goals waiting for their merge task."""
    from app.models.goal import RoomGoal

    out: dict[str, list[str]] = {
        "goals_merged": [], "goals_gone": [], "goals_cleared": [], "goals_unstuck": [], "goals_reworked": [],
    }
    open_goals = list((await db.execute(
        select(RoomGoal).where(
            RoomGoal.room_id == rid, RoomGoal.divergence_state.in_(OPEN_DIVERGENCE_STATES),
        )
    )).scalars().all())
    rework_goals = list((await db.execute(
        select(RoomGoal).where(RoomGoal.room_id == rid, RoomGoal.divergence_rework_task_id.isnot(None))
    )).scalars().all())
    if not open_goals and not rework_goals:
        return out

    promotions: list[tuple[Any, str | None, str]] = []
    changed = False

    if open_goals:
        from app.core.room_git_flow import _working_branch

        working = await _working_branch(rid, db)
        listing = await wsd.list_workspace_branches(str(rid), {})
        existing = {b["name"] for b in listing if b.get("name")}
        shas = {b["name"]: b.get("sha") for b in listing if b.get("name")}
        if existing:
            live = {g.branch_name: working for g in open_goals if g.branch_name in existing}
            info: dict[str, dict] = {}
            if live:
                info = {b["name"]: b for b in await wsd.list_workspace_branches(str(rid), live)}
            for g in open_goals:
                branch = g.branch_name
                if not branch or branch not in existing:
                    out["goals_gone"].append(str(g.id))
                    if dry_run:
                        continue
                    g.divergence_state = "resolved"
                    db.add(g)
                    await db.flush()
                    await _emit_goal(
                        rid, g, db, decision="branch_gone", branch=branch,
                        detail=f"Goal branch {branch or '?'} no longer exists — the divergence is closed.",
                    )
                    changed = True
                    continue
                if info.get(branch, {}).get("merged") is True:
                    out["goals_merged"].append(str(g.id))
                    if dry_run:
                        continue
                    g.divergence_state = "resolved"
                    db.add(g)
                    await db.flush()
                    await _emit_goal(
                        rid, g, db, decision="merged", branch=branch, target=working,
                        detail=f"Goal branch {branch} is already in {working} — the divergence is closed.",
                    )
                    if not _goal_done(g):
                        promotions.append((g, None, "reconciled"))
                    changed = True
                    continue
                if g.divergence_state == "reviewing":
                    if _goal_review_in_flight(g.id) or await _goal_review_started_recently(g, db):
                        continue
                    out["goals_unstuck"].append(str(g.id))
                    if not dry_run:
                        g.divergence_state = "detected"
                        db.add(g)
                        await db.flush()
                        changed = True
                if getattr(g, "divergence_kind", None) == "checks_failed":
                    if await _checks_tips_moved(db, shas, branch, working, goal_id=g.id):
                        out["goals_cleared"].append(str(g.id))
                        if dry_run:
                            continue
                        g.divergence_state = None
                        _clear_kind(g)
                        db.add(g)
                        await db.flush()
                        await _emit_goal(
                            rid, g, db, decision="cleared", branch=branch, target=working,
                            detail=f"Goal branch {branch} or {working} moved since the checks failed — "
                            "merge it again to run the checks on the new result.",
                        )
                        changed = True
                    continue
                report = await wsd.git_divergence_workspace(str(rid), branch, working)
                if report.get("ok") and report.get("conflict") is False:
                    out["goals_cleared"].append(str(g.id))
                    if dry_run:
                        continue
                    g.divergence_state = None
                    _clear_kind(g)
                    db.add(g)
                    await db.flush()
                    await _emit_goal(
                        rid, g, db, decision="cleared", branch=branch, target=working,
                        detail=f"Goal branch {branch} merges cleanly into {working} now — merge it as usual.",
                    )
                    changed = True

    for g in rework_goals:
        task = await db.get(Task, g.divergence_rework_task_id)
        state = _state(task) if task is not None else None
        if task is None or state in (TaskState.CANCELLED, TaskState.SKIPPED):
            # The merge task was dropped: the goal stops waiting for it.
            if dry_run:
                continue
            g.divergence_rework_task_id = None
            db.add(g)
            changed = True
            continue
        if state == TaskState.COMPLETED and task.divergence_state not in OPEN_DIVERGENCE_STATES:
            out["goals_reworked"].append(str(g.id))
            if dry_run:
                continue
            g.divergence_rework_task_id = None
            db.add(g)
            if not _goal_done(g):
                promotions.append((g, task.merge_commit, "divergence_rework"))
            changed = True

    if changed:
        await db.commit()
    if promotions:
        if light:
            _promote_goals_in_background(rid, promotions)
        else:
            await _promote_goals_inline(rid, promotions, db)
            await db.commit()
    if changed:
        logger.info("branch_reconcile: room %s goals %s", rid, {k: len(v) for k, v in out.items() if v})
    return out


async def reconcile_after_git_change(room_id: "UUID | str", db) -> None:
    """Best effort after a merge or a branch deletion: never fails the caller."""
    try:
        rid = _rid(room_id)
        async with _room_lock(rid):
            await reconcile_divergence(rid, db)
            _room_last_run[rid] = time.monotonic()
    except Exception as exc:  # noqa: BLE001
        logger.warning("branch_reconcile: room %s not reconciled: %s", room_id, exc)


async def reconcile_from_state(room_id: "UUID | str", db) -> None:
    """The fallback from ``GET git/state`` (R2): at most every 30 s per room;
    a concurrent request skips instead of waiting; light mode."""
    rid = _rid(room_id)
    last = _room_last_run.get(rid)
    if last is not None and time.monotonic() - last < STATE_RECONCILE_INTERVAL_S:
        return
    lock = _room_lock(rid)
    if lock.locked():
        return
    try:
        async with lock:
            _room_last_run[rid] = time.monotonic()
            await reconcile_divergence(rid, db, light=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("branch_reconcile: room %s not reconciled from git/state: %s", rid, exc)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
