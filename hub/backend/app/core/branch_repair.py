"""Repair a room whose branches were tangled before the branch hygiene fixes.

internal design notes E7. The fixes of E1–E6 keep new
tangles from forming; a room that was already tangled (the 2026-12-10 case)
still carries stale records. ``repair_branches`` runs the pieces once, in
order, and reports what it found in one chat card:

1. E1 — goals whose ``branch_name`` names a branch that is gone lose it (their
   tasks are measured against and merged into the working branch; an active
   goal gets a fresh branch off the working branch with its next task).
2. E2 — the divergence reconciliation, not throttled and not light: merged or
   gone branches close their divergence, cleanly mergeable ones get the merge
   button back, stuck ``reviewing`` returns to ``detected``, goals whose merge
   task landed complete.
3. E4 — the cleanup dry run: merged branches that may go (deleted only on the
   person's yes, from the card or ``git_cleanup_merged``) and those kept.
4. What still needs a person: diverged branches (the divergence review) and
   unmerged work of closed tasks.

Nothing is deleted from git here; the remote is never touched.

``dry_run`` (E8) is the report alone, for a room nobody has looked at yet:
the same three passes decide from git, nothing is written to the DB, no
card is posted. The cleanup list of a dry run may be shorter than after the
real repair: a branch whose open divergence the repair would close is still
"kept — open review" until it is closed.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional
from uuid import UUID

from sqlalchemy.future import select

from app.core import workspaced_client as wsd
from app.core.events import emit_event
from app.models.goal import RoomGoal
from app.models.task import Task

logger = logging.getLogger(__name__)

# reconcile_divergence outcome keys → (subject, what the card says).
_RECONCILE_OUTCOMES = {
    "merged": ("task", "already merged — divergence closed"),
    "gone": ("task", "branch gone — divergence closed"),
    "cleared": ("task", "merges cleanly now — merge button is back"),
    "unstuck": ("task", "stuck review reset — the review can be opened again"),
    "goals_merged": ("goal", "goal branch already merged — divergence closed"),
    "goals_gone": ("goal", "goal branch gone — divergence closed"),
    "goals_cleared": ("goal", "merges cleanly now — merge button is back"),
    "goals_unstuck": ("goal", "stuck review reset — the review can be opened again"),
    "goals_reworked": ("goal", "its merge task has landed — the goal is finished"),
}

# Outcomes after which the branch no longer needs a review ("unstuck" still does).
_SETTLING_OUTCOMES = frozenset(
    f"divergence_{k}" for k in ("merged", "gone", "cleared", "goals_merged", "goals_gone", "goals_cleared")
)


def _value(value: Any) -> str:
    return str(getattr(value, "value", value) or "")


async def _clear_dead_goal_branches(
    rid: UUID, db, existing: set[str], working: str, *, dry_run: bool = False,
) -> list[dict[str, Any]]:
    """E1: ``goal.branch_name`` pointing at a branch that no longer exists."""
    goals = list((await db.execute(
        select(RoomGoal).where(RoomGoal.room_id == rid, RoomGoal.branch_name.isnot(None))
    )).scalars().all())
    dead = [g for g in goals if g.branch_name and g.branch_name not in existing]
    if not dead:
        return []

    tasks = list((await db.execute(
        select(Task).where(
            Task.room_id == rid,
            Task.goal_id.in_([g.id for g in dead]),
            Task.branch_name.isnot(None),
        )
    )).scalars().all())
    live_tasks: dict[Any, list[str]] = {}
    for t in tasks:
        if t.branch_name in existing:
            live_tasks.setdefault(t.goal_id, []).append(t.branch_name)

    fixed: list[dict[str, Any]] = []
    for g in dead:
        branch = g.branch_name
        if not dry_run:
            g.branch_name = None
            db.add(g)
        moved = sorted(live_tasks.get(g.id, []))
        detail = f"goal branch {branch} no longer exists — the record is cleared"
        if moved:
            detail += f"; its task branches ({', '.join(moved)}) are measured against {working}"
        if _value(g.status) == "active":
            detail += f"; the goal's next task cuts a new goal branch off {working}"
        fixed.append({
            "what": "goal_branch_cleared",
            "subject": "goal",
            "id": str(g.id),
            "title": g.title or "",
            "name": branch,
            "detail": detail,
            "rebased": moved,
        })
    if not dry_run:
        await db.flush()
        await db.commit()
    return fixed


async def _reconcile(rid: UUID, db, *, dry_run: bool = False) -> tuple[list[dict[str, Any]], Optional[str]]:
    """E2 once, under the reconciliation's room lock; outcomes as card entries."""
    from app.core import branch_reconcile as br

    try:
        async with br._room_lock(rid):
            out = await br.reconcile_divergence(rid, db, dry_run=dry_run)
            if not dry_run:
                br._room_last_run[rid] = time.monotonic()
    except Exception as exc:  # noqa: BLE001 — the rest of the repair still reports
        logger.warning("branch_repair: room %s reconciliation failed: %s", rid, exc)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return [], f"the divergence check failed: {exc}"

    task_ids = {i for k, ids in out.items() if not k.startswith("goals_") for i in ids}
    goal_ids = {i for k, ids in out.items() if k.startswith("goals_") for i in ids}
    tasks = {
        str(t.id): t for t in (await db.execute(
            select(Task).where(Task.id.in_([UUID(i) for i in task_ids]))
        )).scalars().all()
    } if task_ids else {}
    goals = {
        str(g.id): g for g in (await db.execute(
            select(RoomGoal).where(RoomGoal.id.in_([UUID(i) for i in goal_ids]))
        )).scalars().all()
    } if goal_ids else {}

    fixed: list[dict[str, Any]] = []
    for key, ids in out.items():
        subject, detail = _RECONCILE_OUTCOMES.get(key, ("task", key))
        for i in ids:
            row = (goals if subject == "goal" else tasks).get(i)
            fixed.append({
                "what": f"divergence_{key}",
                "subject": subject,
                "id": i,
                "title": (getattr(row, "title", "") or "") if row is not None else "",
                "name": getattr(row, "branch_name", None) if row is not None else None,
                "detail": detail,
            })
    return fixed, None


def _needs_review(state: Any, settled: frozenset = frozenset()) -> list[dict[str, Any]]:
    """Branches only a person can settle, from the tree the panel shows.

    ``settled`` — branch names a dry run's reconciliation would close or clear:
    the tree still shows them diverged, the real repair would not.
    """
    from app.core.branch_cleanup import flatten

    out: list[dict[str, Any]] = []
    for node in flatten(state.branches):
        if node.kind in ("main", "dev") or node.retired or node.merged is True:
            continue
        if node.name in settled:
            continue
        entity = node.entity
        reason = None
        if node.diverged:
            reason = (
                f"the checks fail on the merge result with {node.base}"
                if node.divergence_kind == "checks_failed"
                else f"diverged from {node.base}"
            ) + " — open the Divergence review on the branch"
        elif node.base_missing:
            reason = "its base cannot be read — compare it with the working branch"
        elif node.action == "return_to_review":
            reason = "unmerged work of a closed task — return it to review or delete the branch"
        if reason is None:
            continue
        out.append({
            "name": node.name,
            "kind": node.kind,
            "base": node.base,
            "title": (entity.title if entity is not None else "") or "",
            "entity_type": entity.type if entity is not None else None,
            "entity_id": entity.id if entity is not None else None,
            "divergence_kind": node.divergence_kind,
            "reason": reason,
        })
    return out


def summary_line(fixed: list, candidates: list, needs_review: list, *, dry_run: bool = False) -> str:
    if dry_run:
        parts = [f"{len(fixed)} record(s) would be fixed" if fixed else "no stale records"]
    else:
        parts = [f"{len(fixed)} record(s) fixed" if fixed else "no stale records"]
    if candidates:
        parts.append(f"{len(candidates)} merged branch(es) can be deleted")
    if needs_review:
        parts.append(f"{len(needs_review)} branch(es) need a review")
    head = "Branch repair (report only, nothing changed): " if dry_run else "Branch repair: "
    return head + ", ".join(parts) + "."


async def repair_branches(
    room_id: "UUID | str",
    db,
    *,
    actor_user_id: Optional[UUID] = None,
    via: str = "panel",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run E1 → E2 → E4 dry run once and post one ``BRANCHES_REPAIRED`` card.

    ``{ok, dry_run, working_branch, fixed, cleanup: {candidates, skipped},
    needs_review, warnings, summary, error?}``. ``ok=False`` only when
    workspaced cannot list the branches — then nothing is changed and no card
    is posted. ``dry_run`` — the report only: ``fixed`` lists what the repair
    would fix, nothing is written and no card is posted.
    """
    from app.api.v1.git import build_git_state
    from app.core import branch_cleanup
    from app.core.room_git_flow import _working_branch

    rid = room_id if isinstance(room_id, UUID) else UUID(str(room_id))
    working = await _working_branch(rid, db)
    listing = await wsd.list_workspace_branches(str(rid), {})
    existing = {b["name"] for b in listing if b.get("name")}
    if not existing:
        return {
            "ok": False, "dry_run": dry_run, "working_branch": working, "fixed": [],
            "cleanup": {"candidates": [], "skipped": []}, "needs_review": [], "warnings": [],
            "summary": "",
            "error": "the workspace is not reachable — nothing was changed; try again in a moment",
        }

    warnings: list[str] = []
    fixed = await _clear_dead_goal_branches(rid, db, existing, working, dry_run=dry_run)
    reconciled, warn = await _reconcile(rid, db, dry_run=dry_run)
    fixed.extend(reconciled)
    if warn:
        warnings.append(warn)

    state = await build_git_state(rid, db)
    plan = await branch_cleanup.plan_cleanup(rid, db, state=state)
    if not plan.get("ok"):
        warnings.append(plan.get("error") or "the cleanup dry run failed")
    cleanup = {"candidates": plan.get("candidates") or [], "skipped": plan.get("skipped") or []}
    settled = frozenset(
        f["name"] for f in reconciled
        if dry_run and f.get("name") and f["what"] in _SETTLING_OUTCOMES
    )
    needs_review = _needs_review(state, settled)
    summary = summary_line(fixed, cleanup["candidates"], needs_review, dry_run=dry_run)

    if dry_run:
        logger.info(
            "branch_repair: room %s dry run fixed=%d candidates=%d review=%d",
            rid, len(fixed), len(cleanup["candidates"]), len(needs_review),
        )
        return {
            "ok": True,
            "dry_run": True,
            "working_branch": working,
            "fixed": fixed,
            "cleanup": cleanup,
            "needs_review": needs_review,
            "warnings": warnings,
            "summary": summary,
        }

    await emit_event(
        room_id=rid,
        event_type="BRANCHES_REPAIRED",
        content=summary,
        db=db,
        metadata={
            "working_branch": working,
            "fixed": fixed,
            "cleanup": cleanup,
            "needs_review": needs_review,
            "warnings": warnings,
            "via": via,
            "by": str(actor_user_id) if actor_user_id else None,
        },
    )
    await db.commit()
    logger.info(
        "branch_repair: room %s fixed=%d candidates=%d review=%d",
        rid, len(fixed), len(cleanup["candidates"]), len(needs_review),
    )
    return {
        "ok": True,
        "dry_run": False,
        "working_branch": working,
        "fixed": fixed,
        "cleanup": cleanup,
        "needs_review": needs_review,
        "warnings": warnings,
        "summary": summary,
    }


def format_report(res: dict[str, Any]) -> str:
    """The repair result as text, for ChatMaster's ``git_repair_branches``."""
    if not res.get("ok"):
        return f"Error: {res.get('error') or 'the repair did not run'}"
    lines = [res.get("summary") or ""]
    fixed_label = "would fix" if res.get("dry_run") else "fixed"
    for f in res.get("fixed") or []:
        title = f" '{f['title'][:60]}'" if f.get("title") else ""
        name = f" ({f['name']})" if f.get("name") else ""
        lines.append(f"- {fixed_label}: {f['subject']}{title}{name} — {f['detail']}")
    cleanup = res.get("cleanup") or {}
    for c in cleanup.get("candidates") or []:
        lines.append(f"- can be deleted: {c['name']} — merged into {c.get('merged_into')}")
    for s in cleanup.get("skipped") or []:
        lines.append(f"- merged but kept: {s['name']} — {s.get('reason')}")
    for r in res.get("needs_review") or []:
        lines.append(f"- needs review: {r['name']} — {r['reason']}")
    for w in res.get("warnings") or []:
        lines.append(f"- warning: {w}")
    if res.get("dry_run"):
        lines.append(
            "Nothing was changed. Call git_repair_branches without dry_run to apply the fixes; "
            "branches are deleted only after that, on the person's yes."
        )
    elif cleanup.get("candidates"):
        lines.append(
            "The person sees the same report as a card in the chat with a delete button; "
            "or call git_cleanup_merged with apply=true to ask them."
        )
    return "\n".join(lines)
