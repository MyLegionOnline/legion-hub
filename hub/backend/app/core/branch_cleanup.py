"""Branch cleanup and merge as Legion actions.

internal design notes E4. Clearing out merged branches and
merging a branch are things Legion does itself — a button in the Git panel and
ChatMaster tools — not a task handed to an agent with bash (which is how the
2026-12-10 room ended up with more branches and a broken dev).

* :func:`plan_cleanup` — the dry run: every local branch whose work is already
  in its base or in the working branch, split into ``candidates`` (safe to
  delete) and ``skipped`` (merged, but kept, with the reason).
* :func:`apply_cleanup` — deletes candidates (all, or the names given). Each
  branch is checked again under the room's git lock and tag-backed under
  ``refs/legion/trash/``; tasks whose branch went get ``divergence_state =
  resolved``, goals lose ``branch_name``; the reconciliation (E2) runs after.
* :func:`merge_branch` — what the panel's merge button does for that branch
  (Gate 1 approval, the goal gate, the direct fold of a finished task or goal,
  a plain merge of a loose branch), for ChatMaster's ``git_merge_branch``.
* :func:`format_status` — the branch tree as text with reasons, for
  ``git_branches_status``.

Never touched: the release and working branches, branches of live sessions,
of tasks that are not finished, of active goals, of running pipeline runs,
branches held by a task tree, and the remote.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable, Optional
from uuid import UUID

from sqlalchemy.future import select

from app.core import workspaced_client as wsd
from app.core.events import emit_event
from app.models.goal import GoalStatus, RoomGoal
from app.models.task import Task, TaskState

logger = logging.getLogger(__name__)

_FINISHED_TASK_STATES = {
    TaskState.COMPLETED, TaskState.CANCELLED, TaskState.CONTINUED, TaskState.SKIPPED,
}
_OPEN_DIVERGENCE = ("detected", "reviewing", "reviewed")


class BranchActionError(Exception):
    """A refused or failed branch action; ``str()`` is for the person or ChatMaster."""

    def __init__(self, message: str, *, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def _state(value: Any) -> Optional[TaskState]:
    if isinstance(value, TaskState):
        return value
    try:
        return TaskState(value)
    except ValueError:
        return None


def _value(value: Any) -> str:
    return str(getattr(value, "value", value))


def flatten(nodes: Iterable[Any]) -> list[Any]:
    """Every node of the git/state branch tree, parents before children."""
    out: list[Any] = []
    stack = list(nodes)[::-1]
    while stack:
        node = stack.pop()
        out.append(node)
        stack.extend(list(node.children or [])[::-1])
    return out


def skip_reason(
    node: Any,
    *,
    worktree: bool,
    working_sha: Optional[str],
    sha: Optional[str],
    task: Optional[Task],
    goal: Optional[RoomGoal],
    run_status: Optional[str],
    run_terminal: bool,
) -> Optional[str]:
    """Why a merged branch must stay, or None when it may be deleted."""
    if worktree:
        return "a task tree has it checked out"
    entity = node.entity
    if node.kind == "session" and entity is not None:
        return "a live session works on it"
    if task is not None:
        if getattr(task, "worktree", None):
            return "the task still has its own tree"
        state = _state(task.state)
        if state not in _FINISHED_TASK_STATES:
            return f"its task is {_value(task.state)}"
        if getattr(task, "divergence_state", None) in _OPEN_DIVERGENCE:
            return "a divergence review is open"
    if goal is not None:
        if goal.status == GoalStatus.ACTIVE or _value(goal.status) == "active":
            return "its goal is still active"
        if goal.review_state in ("testing", "waiting_review"):
            return "the goal review is open"
        if getattr(goal, "divergence_state", None) in _OPEN_DIVERGENCE:
            return "a divergence review is open"
    if node.kind == "pipeline" and run_status is not None and not run_terminal:
        return f"its pipeline run is {run_status}"
    if node.kind == "other" and sha and working_sha and sha == working_sha:
        # Same commit as the working branch: a branch someone just cut, not
        # finished work — nothing to tell the two apart, so keep it.
        return "it points at the same commit as the working branch"
    if not getattr(node, "can_delete", True):
        return "work on it is live"
    return None


async def plan_cleanup(room_id: UUID, db, *, state: Any = None) -> dict[str, Any]:
    """The dry run. ``{ok, working_branch, candidates, skipped, error?}``.

    Each entry: ``{name, kind, base, merged_into, title, entity_type,
    entity_id}`` plus ``reason`` for a skipped one. Branches that are not
    merged are not listed at all. ``state`` — a fresh ``build_git_state``
    result the caller already has.
    """
    from app.api.v1.git import build_git_state

    if state is None:
        state = await build_git_state(room_id, db)
    working = state.flow.working_branch
    nodes = [n for n in flatten(state.branches) if n.kind not in ("main", "dev")]
    bases = {n.name: n.base for n in nodes if n.base}

    merged = await wsd.git_merged_branches_workspace(str(room_id), bases, working_branch=working)
    if merged is None:
        return {
            "ok": False, "working_branch": working, "candidates": [], "skipped": [],
            "error": "the workspace is not reachable — try again in a moment",
        }
    info = {b["name"]: b for b in merged.get("branches") or []}
    working_sha = merged.get("working_sha")

    names = [n.name for n in nodes]
    tasks = {
        t.branch_name: t for t in (await db.execute(
            select(Task).where(Task.room_id == room_id, Task.branch_name.in_(names))
        )).scalars().all()
    } if names else {}
    goals = {
        g.branch_name: g for g in (await db.execute(
            select(RoomGoal).where(RoomGoal.room_id == room_id, RoomGoal.branch_name.in_(names))
        )).scalars().all()
    } if names else {}
    runs: dict[str, str] = {}
    pipeline_names = [n.name for n in nodes if n.kind == "pipeline"]
    if pipeline_names:
        from app.models.pipeline import PipelineRun

        runs = {
            rb: status for rb, status in (await db.execute(
                select(PipelineRun.run_branch, PipelineRun.status).where(
                    PipelineRun.room_id == room_id, PipelineRun.run_branch.in_(pipeline_names),
                )
            )).all()
        }
    from app.models.pipeline import RUN_TERMINAL_STATUSES

    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for node in nodes:
        b = info.get(node.name)
        if not b or not b.get("merged_into"):
            continue
        entity = node.entity
        entry = {
            "name": node.name,
            "kind": node.kind,
            "base": node.base,
            "merged_into": b["merged_into"],
            "title": (entity.title if entity is not None else "") or "",
            "entity_type": entity.type if entity is not None else None,
            "entity_id": entity.id if entity is not None else None,
        }
        run_status = runs.get(node.name)
        reason = skip_reason(
            node,
            worktree=bool(b.get("worktree")),
            working_sha=working_sha,
            sha=b.get("sha"),
            task=tasks.get(node.name) if node.kind == "task" else None,
            goal=goals.get(node.name) if node.kind == "goal" else None,
            run_status=run_status,
            run_terminal=run_status in RUN_TERMINAL_STATUSES,
        )
        if reason:
            skipped.append({**entry, "reason": reason})
        else:
            candidates.append(entry)
    return {"ok": True, "working_branch": working, "candidates": candidates, "skipped": skipped}


async def apply_cleanup(
    room_id: UUID,
    db,
    *,
    names: Optional[list[str]] = None,
    actor_user_id: Optional[UUID] = None,
    via: str = "panel",
) -> dict[str, Any]:
    """Delete the candidates of a fresh dry run (only ``names``, when given).

    ``{ok, deleted, kept: [{name, reason}], backup_refs, skipped, error?}``.
    A name that is no longer a candidate lands in ``kept`` with its reason.
    """
    plan = await plan_cleanup(room_id, db)
    if not plan["ok"]:
        return {**plan, "deleted": [], "kept": [], "backup_refs": {}}
    by_name = {c["name"]: c for c in plan["candidates"]}
    skipped_by_name = {s["name"]: s["reason"] for s in plan["skipped"]}

    kept: list[dict[str, str]] = []
    if names is None:
        chosen = list(by_name)
    else:
        chosen = []
        for name in dict.fromkeys(n for n in names if n):
            if name in by_name:
                chosen.append(name)
            else:
                kept.append({"name": name, "reason": skipped_by_name.get(name, "not merged")})
    if not chosen:
        return {
            "ok": True, "deleted": [], "kept": kept, "backup_refs": {},
            "skipped": plan["skipped"], "working_branch": plan["working_branch"],
        }

    try:
        res = await wsd.git_discard_merged_workspace(
            str(room_id),
            {name: by_name[name]["base"] for name in chosen},
            working_branch=plan["working_branch"],
        )
    except wsd.WorkspaceGitBusyError:
        raise BranchActionError("The working tree is busy — try again.") from None
    except Exception as exc:  # noqa: BLE001
        logger.warning("apply_cleanup: workspaced failed for room %s: %s", room_id, exc)
        raise BranchActionError(f"workspaced unavailable: {exc}", status=502) from None

    deleted: list[str] = list(res.get("deleted") or [])
    kept.extend(
        {"name": k.get("name", ""), "reason": k.get("reason", "")}
        for k in res.get("kept") or []
    )
    backup_refs: dict[str, str] = dict(res.get("backup_refs") or {})

    if deleted:
        for task in (await db.execute(
            select(Task).where(Task.room_id == room_id, Task.branch_name.in_(deleted))
        )).scalars().all():
            task.divergence_state = "resolved"
            db.add(task)
        for goal in (await db.execute(
            select(RoomGoal).where(RoomGoal.room_id == room_id, RoomGoal.branch_name.in_(deleted))
        )).scalars().all():
            goal.branch_name = None
            db.add(goal)
        await db.flush()
        await emit_event(
            room_id=room_id,
            event_type="BRANCHES_CLEANED",
            content=(
                f"Merged branches cleaned up: {', '.join(deleted)} "
                "(backup tags under refs/legion/trash/)."
            ),
            db=db,
            metadata={
                "deleted": deleted,
                "backup_refs": backup_refs,
                "kept": kept,
                "via": via,
                "by": str(actor_user_id) if actor_user_id else None,
            },
        )
    await db.commit()

    if deleted:
        from app.core.branch_reconcile import reconcile_after_git_change

        await reconcile_after_git_change(room_id, db)

    return {
        "ok": bool(res.get("ok", True)),
        "deleted": deleted,
        "kept": kept,
        "backup_refs": backup_refs,
        "skipped": plan["skipped"],
        "working_branch": plan["working_branch"],
        "error": res.get("stderr") or None,
    }


# ── Merge through Legion's own path ──────────────────────────────────────────


async def find_node(room_id: UUID, name: str, db) -> tuple[Any, Any]:
    from app.api.v1.git import build_git_state

    state = await build_git_state(room_id, db)
    for node in flatten(state.branches):
        if node.name == name:
            return state, node
    return state, None


def merge_refusal(node: Any, state: Any) -> Optional[str]:
    """Why the merge button would not be offered for ``node``, or None."""
    working = state.flow.working_branch
    if node.kind == "main":
        return f"'{node.name}' is the release branch: it moves only through a promotion of {working}."
    if node.kind == "dev":
        return f"'{node.name}' is the working branch: promote it to the release branch instead."
    if node.merged is True:
        return f"'{node.name}' is already merged into {node.base or working}."
    if node.diverged:
        return (
            f"'{node.name}' has diverged from {node.base or working}: it needs the divergence "
            "review (the 'Divergence review' button on the branch in the Git panel)."
        )
    if node.action != "merge":
        entity = node.entity
        if entity is not None and entity.type == "task":
            return f"its task is {entity.state}: a task branch merges after the task's review."
        if entity is not None and entity.type == "goal":
            return f"its goal is {entity.state}: a goal branch merges when the goal is finished."
        if entity is not None and entity.type == "session":
            return "a live session works on it."
        if entity is not None and entity.type == "pipeline_run":
            return f"its pipeline run is {entity.state}: the branch merges after the run finishes."
        return f"'{node.name}' cannot be merged from here."
    return None


async def merge_branch(
    room_id: UUID, name: str, db, *, user_id: Optional[UUID] = None,
) -> dict[str, Any]:
    """Merge ``name`` the way the panel's merge button does. ``{ok, target, detail}``.

    Raises :class:`BranchActionError` when the branch may not be merged here or
    the merge did not go through (a conflict points to the divergence review).
    """
    state, node = await find_node(room_id, name, db)
    if node is None:
        raise BranchActionError(f"No branch '{name}' in this room.", status=404)
    refusal = merge_refusal(node, state)
    if refusal:
        raise BranchActionError(refusal)

    entity = node.entity
    if node.kind == "task" and entity is not None:
        return await _merge_task(room_id, UUID(entity.id), db, user_id=user_id)
    if node.kind == "goal" and entity is not None:
        return await _merge_goal(room_id, UUID(entity.id), db, state, user_id=user_id)
    if node.kind == "pipeline" and entity is not None:
        return await _merge_pipeline_run(room_id, UUID(entity.id), db)
    return await _merge_loose(room_id, node.name, db, state.flow.working_branch)


async def _merge_task(room_id: UUID, task_id: UUID, db, *, user_id: Optional[UUID]) -> dict[str, Any]:
    from app.core.room_git_flow import merge_task_branch

    task = await db.get(Task, task_id)
    if task is None or task.room_id != room_id:
        raise BranchActionError("The task of this branch is gone.", status=404)

    if _state(task.state) == TaskState.WAITING_REVIEW:
        # Gate 1 approval — the same path as the person's "approve".
        from app.core.waiting_reply import _approve_task
        from app.models.room import Room
        from app.models.user import User

        room = await db.get(Room, room_id)
        user = await db.get(User, user_id) if user_id else None
        await _approve_task(room, user, task, db)
        await db.commit()
        await db.refresh(task)
        if _state(task.state) != TaskState.COMPLETED:
            raise BranchActionError(
                f"'{task.branch_name}' did not merge cleanly: the task stays in review; "
                "open the divergence review of the branch in the Git panel."
            )
        return {"ok": True, "target": None, "detail": f"Task '{task.title}' approved and merged."}

    result = await merge_task_branch(str(room_id), task, db)
    if result.get("checks_failed"):
        await db.commit()
        failed = ", ".join((result.get("merge_checks") or {}).get("failed") or []) or "the checks"
        raise BranchActionError(
            f"Branch {result.get('branch')} merges into {result.get('target')}, but {failed} fail "
            "on the result; nothing was merged — open the divergence review of the branch in the Git panel."
        )
    if result.get("conflict"):
        await db.commit()
        raise BranchActionError(
            f"Branch {result.get('branch')} has diverged from {result.get('target')} — "
            "open the divergence review of the branch in the Git panel."
        )
    if not result.get("ok"):
        raise BranchActionError(result.get("stderr") or "merge failed", status=422)
    task.merge_commit = result.get("sha")
    db.add(task)
    await emit_event(
        room_id=room_id,
        event_type="TASK_MERGED",
        content=f"Task '{task.title}' merged into {result.get('target')}.",
        db=db,
        task_id=task.id,
        metadata={
            "task_id": str(task.id),
            "branch": result.get("branch"),
            "target": result.get("target"),
            "merge_commit": task.merge_commit,
            "via": "legion_merge",
            "merge_checks": result.get("merge_checks"),
        },
    )
    await db.commit()
    return {"ok": True, "target": result.get("target"), "detail": f"Task '{task.title}' merged."}


async def _merge_goal(
    room_id: UUID, goal_id: UUID, db, state: Any, *, user_id: Optional[UUID],
) -> dict[str, Any]:
    from app.core.room_git_flow import merge_goal_branch_direct, resolve_goal_review

    goal = await db.get(RoomGoal, goal_id)
    if goal is None or goal.room_id != room_id:
        raise BranchActionError("The goal of this branch is gone.", status=404)
    working = state.flow.working_branch

    if goal.review_state == "waiting_review":
        result = await resolve_goal_review(
            str(room_id), goal, db, decision="approve", note=None, force=False, resolved_by=user_id,
        )
    else:
        result = await merge_goal_branch_direct(str(room_id), goal, db)
    await db.commit()

    if result.get("blocked") and result.get("reason") == "uncovered_must":
        codes = ", ".join(r.get("code", "?") for r in result.get("uncovered_must") or [])
        raise BranchActionError(
            f"Required requirements of the goal are not covered ({codes}): the person decides "
            "in the goal review whether to merge anyway."
        )
    if result.get("blocked"):
        raise BranchActionError(
            f"CI on the goal branch is {result.get('ci_status')!r}: the person decides in the "
            "goal review whether to merge anyway."
        )
    if result.get("checks_failed"):
        raise BranchActionError(
            f"The goal branch merges into {working}, but the checks fail on the result; nothing "
            "was merged — open the divergence review of the goal branch in the Git panel."
        )
    if result.get("conflict"):
        raise BranchActionError(
            f"The goal branch did not merge cleanly into {working} — open the divergence "
            "review of the goal branch in the Git panel."
        )
    if not result.get("ok"):
        raise BranchActionError(f"Goal merge failed: {result.get('error')}", status=502)
    return {"ok": True, "target": working, "detail": f"Goal '{goal.title}' merged into {working}."}


async def _merge_pipeline_run(room_id: UUID, run_id: UUID, db) -> dict[str, Any]:
    from app.core.pipelines import runs as engine
    from app.core.pipelines.landing import ReviewError
    from app.models.pipeline import PipelineRun

    run = await db.get(PipelineRun, run_id)
    if run is None or run.room_id != room_id:
        raise BranchActionError("The pipeline run of this branch is gone.", status=404)
    try:
        target = await engine.merge_run_branch(run, db)
    except ReviewError as exc:
        raise BranchActionError(f"{exc}.") from None
    return {"ok": True, "target": target, "detail": f"'{run.run_branch}' merged into {target}."}


async def _merge_loose(room_id: UUID, name: str, db, working: str) -> dict[str, Any]:
    from app.core.merge_checks import merge_with_checks
    from app.core.room_git_flow import keep_live_head

    async with keep_live_head(room_id, db, merged_branch=name):
        result = await merge_with_checks(
            room_id, db, branch=name, target=working, message=None, strategy="theirs",
            scope="quick", working_branch=working,
        )
    if result.get("checks_failed"):
        await db.commit()
        failed = ", ".join((result.get("merge_checks") or {}).get("failed") or []) or "the checks"
        raise BranchActionError(
            f"'{name}' merges into {working}, but {failed} fail on the result; nothing was merged. "
            f"A task can merge {working} into its own branch and fix it there."
        )
    if result.get("conflict"):
        await emit_event(
            room_id=room_id,
            event_type="GIT_CONFLICT",
            content=f"Conflict while merging branch {name} into {working} — resolve manually",
            db=db,
            metadata={"branch": name, "target": working},
        )
        await db.commit()
        raise BranchActionError(
            f"'{name}' conflicts with {working}; nothing was merged. A task can merge "
            f"{working} into its own branch and resolve the conflict there."
        )
    if not result.get("ok"):
        raise BranchActionError(result.get("stderr") or "merge failed", status=422)
    await db.commit()
    from app.core.branch_reconcile import reconcile_after_git_change

    await reconcile_after_git_change(room_id, db)
    return {"ok": True, "target": working, "detail": f"'{name}' merged into {working}."}


# ── Status text for ChatMaster ───────────────────────────────────────────────


def _node_line(node: Any) -> str:
    parts = [f"{node.name} [{node.kind}]"]
    entity = node.entity
    if entity is not None and entity.type != "session":
        parts.append(f"{entity.type} '{(entity.title or '')[:60]}' ({entity.state})")
    elif entity is not None:
        parts.append("live session")
    if node.base_missing:
        parts.append("base deleted")
    elif node.ahead is not None and node.behind is not None:
        parts.append(f"ahead {node.ahead} / behind {node.behind}")
    if node.merged is True:
        parts.append(f"merged into {node.base}")
    if node.diverged:
        parts.append(f"DIVERGED ({node.divergence_state}) — needs the divergence review")
    if node.action == "merge" and not node.diverged:
        parts.append("ready to merge")
    elif node.action == "promote":
        parts.append("can be promoted")
    elif node.action == "return_to_review":
        parts.append("unmerged work of a closed task")
    return " — ".join(parts)


def format_status(state: Any, plan: Optional[dict[str, Any]] = None) -> str:
    """The branch tree the person sees, as indented text, plus the cleanup dry run."""
    lines = [
        f"Working branch: {state.flow.working_branch}; release branch: {state.flow.release_branch}.",
    ]

    def walk(nodes: Iterable[Any], depth: int) -> None:
        for node in nodes:
            lines.append("  " * depth + "- " + _node_line(node))
            walk(node.children or [], depth + 1)

    walk(state.branches, 0)
    if state.gates:
        lines.append("Open gates:")
        for gate in state.gates:
            lines.append(f"- {gate.kind}: {gate.title} ({gate.branch})")
    if plan is not None and plan.get("ok"):
        if plan["candidates"]:
            lines.append(
                "Merged branches that git_cleanup_merged would delete: "
                + ", ".join(c["name"] for c in plan["candidates"]) + "."
            )
        for s in plan.get("skipped") or []:
            lines.append(f"Merged but kept: {s['name']} — {s['reason']}.")
    return "\n".join(lines)
