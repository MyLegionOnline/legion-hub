"""An agent in a task does not move the room's other branches.

internal design notes E5 (R3). A task's agent works on
``task/<id>``; its bash runs git straight in the room container, and nothing
kept it from ``git checkout dev && git merge …``: the working branch moved
past Legion's merge path (no Gate, no checks) and the task branch diverged
from it. Around each synchronous bash call of a task, workspaced takes a
snapshot of the refs the task must leave alone (``main``, the working branch,
``goal/*``, other ``task/*``) and afterwards rolls back whatever the agent
moved: the moved tip is kept under ``refs/legion/trash/``, the ref returns to
where Legion last left it, HEAD returns to the task branch, and the agent is
told why. Merging another branch *into its own task branch* stays allowed —
that is how a task resolves a conflict by hand.

Background commands are not covered: they run after the call returns.
Everything here is best effort: a failed snapshot or restore never fails the
agent's command.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)


@dataclass
class TaskRefGuard:
    """What a task's bash call needs to guard refs, resolved before the DB is released."""

    room_id: str
    task_id: str
    task_branch: str
    working_branch: str
    tree: Optional[str]
    snapshot: Optional[dict[str, Any]] = None


async def prepare_task_ref_guard(ctx: Any) -> Optional[TaskRefGuard]:
    """The guard for this call, or ``None`` outside a task. Reads the DB; never raises."""
    task_id = getattr(ctx, "task_id", None)
    room_id = getattr(ctx, "room_id", None)
    db = getattr(ctx, "db", None)
    if task_id is None or room_id is None or db is None:
        return None
    try:
        from sqlalchemy.future import select

        from app.core.room_git_flow import room_working_branch, task_branch_name
        from app.core.tools.registry import ctx_tree
        from app.models.task import Task

        task = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
        if task is None:
            return None
        branch = getattr(task, "branch_name", None)
        return TaskRefGuard(
            room_id=str(room_id),
            task_id=str(task_id),
            task_branch=branch if isinstance(branch, str) and branch else task_branch_name(task_id),
            working_branch=await room_working_branch(room_id, db),
            tree=await ctx_tree(ctx),
        )
    except Exception:  # noqa: BLE001
        logger.warning("ref guard: could not prepare for task %s", task_id, exc_info=True)
        return None


async def snapshot(guard: Optional[TaskRefGuard]) -> None:
    """Take the snapshot right before the command (inside the room's bash lock)."""
    if guard is None:
        return
    from app.core import workspaced_client as wsd

    try:
        snap = await wsd.git_guard_refs_snapshot(
            guard.room_id, guard.task_branch, working_branch=guard.working_branch
        )
    except Exception:  # noqa: BLE001
        logger.warning("ref guard: snapshot failed in room %s", guard.room_id, exc_info=True)
        return
    if snap.get("ok"):
        guard.snapshot = snap
    else:
        logger.info(
            "ref guard: no snapshot in room %s: %s",
            guard.room_id, snap.get("stderr") or ("busy" if snap.get("busy") else "?"),
        )


async def restore(guard: Optional[TaskRefGuard]) -> Optional[dict[str, Any]]:
    """Roll back what the command moved; the workspaced result when something moved."""
    if guard is None or guard.snapshot is None:
        return None
    from app.core import workspaced_client as wsd

    snap, guard.snapshot = guard.snapshot, None
    try:
        res = await wsd.git_guard_refs_restore(
            guard.room_id, snap, task_branch=guard.task_branch, tree=guard.tree
        )
    except Exception:  # noqa: BLE001
        logger.warning("ref guard: restore failed in room %s", guard.room_id, exc_info=True)
        return None
    if res.get("busy"):
        logger.warning("ref guard: room %s busy, moved refs were not checked", guard.room_id)
        return None
    return res if res.get("moved") else None


def agent_note(guard: TaskRefGuard, res: dict[str, Any]) -> str:
    """The error the agent reads after its command moved guarded refs."""
    moved = [str(b) for b in res.get("moved") or []]
    shown = ", ".join(f"`{b}`" for b in moved)
    lines = [
        f"Error: this command moved {shown}, which an agent in a task must not change; "
        "Legion rolled it back.",
        f"Only Legion moves `{guard.working_branch}`, goal branches and other tasks' "
        "branches — when it merges your task. Work in your task branch "
        f"`{guard.task_branch}`; to bring another branch in, run `git merge <branch>` "
        "while you are on it.",
    ]
    backups = [b for b in res.get("backups") or [] if b.get("backup_ref")]
    if backups:
        lines.append(
            "The moved state is saved: "
            + ", ".join(f"`{b['branch']}` → {b['backup_ref']}" for b in backups)
            + "."
        )
    if res.get("head_restored"):
        lines.append(f"Your checkout is back on `{guard.task_branch}`.")
    if res.get("head_backup"):
        lines.append(
            "Uncommitted changes that blocked the switch were saved as "
            f"{res['head_backup']} (`git stash apply {res['head_backup']}` brings them back)."
        )
    failed = [str(f.get("branch")) for f in res.get("failed") or []]
    if failed:
        lines.append(
            "Could not roll back: " + ", ".join(f"`{b}`" for b in failed)
            + ". Do not touch them further; tell the ChatMaster."
        )
    return "\n".join(lines)


async def report(ctx: Any, guard: TaskRefGuard, res: dict[str, Any]) -> None:
    """Record the rollback as a room event (the Git panel refreshes on it)."""
    try:
        from app.core.events import emit_event

        await emit_event(
            room_id=ctx.room_id,
            event_type="BRANCH_REFS_RESTORED",
            content=(
                "An agent's command in a task moved "
                + ", ".join(res.get("moved") or [])
                + "; Legion rolled it back (backup tags under refs/legion/trash/)."
            ),
            db=ctx.db,
            task_id=ctx.task_id,
            metadata={
                "moved": res.get("moved") or [],
                "backups": res.get("backups") or [],
                "failed": res.get("failed") or [],
                "head_restored": bool(res.get("head_restored")),
                "head_backup": res.get("head_backup"),
                "task_branch": guard.task_branch,
                "session_id": str(getattr(ctx, "session_id", "") or ""),
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning("ref guard: event failed in room %s", guard.room_id, exc_info=True)
