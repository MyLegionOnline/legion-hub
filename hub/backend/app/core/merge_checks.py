"""Checks on the merge result before a merge into the working branch.

internal design notes E6. Gate 1 checked the task branch,
the goal review checked the goal branch, the hand and direct merges checked
nothing — and git happily merged two versions of one function that each built
on their own side into a working branch that did not build (2026-12-10).

Every merge into the room's working branch now goes through
``merge_with_checks``:

* workspaced builds the commit the merge would give (``merge-tree`` +
  ``commit-tree``, no ref moves) and runs the room's declared checks on it in a
  throwaway worktree — scope ``quick`` for a task, ``full`` for a goal (R4);
* failed → nothing is merged; the subject (task or goal) is parked with
  ``divergence_state="detected"`` / ``divergence_kind="checks_failed"`` and a
  ``MERGE_CHECKS_FAILED`` event carries the failure for the review;
* passed → the real merge runs with ``expected_tips``: if either side moved
  during the checks the merge is refused and the whole thing runs once more;
* no checks declared, or ``ci_provider == "none"`` → the merge goes through and
  the result says so (``merge_checks.status = "not_declared"``, R5);
* ``force`` → no checks, a ``MERGE_CHECKS_BYPASSED`` event records it;
* workspaced cannot run the preview (an old service, a transport error) →
  fail-open like Gate 1, with ``status = "unavailable"`` in the result.

A merge whose checks passed is remembered in this process for its exact tips,
so a goal review that checked ``dev + goal`` does not run the full suite again
when the person approves it a minute later.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Literal
from uuid import UUID

logger = logging.getLogger(__name__)

KIND_CONFLICT = "conflict"
KIND_CHECKS_FAILED = "checks_failed"

CHECKS_FAILED_EVENT = "MERGE_CHECKS_FAILED"
CHECKS_BYPASSED_EVENT = "MERGE_CHECKS_BYPASSED"

# status of ``merge_checks`` in a merge result
PASSED = "passed"
FAILED = "failed"
NOT_DECLARED = "not_declared"
SKIPPED = "skipped"        # not a merge into the working branch, or the room opted out
FORCED = "forced"
UNAVAILABLE = "unavailable"
CONFLICT = "conflict"

_OPEN = ("detected", "reviewing", "reviewed")
_VERIFIED_TTL_S = 24 * 3600
_MAX_ATTEMPTS = 2
_TAIL_CHARS = 1500

# (room, target sha, branch sha, scope, strategy) → when the checks passed.
_verified: dict[tuple[str, str, str, str, str], float] = {}


def _rid(room_id: "UUID | str") -> UUID:
    return room_id if isinstance(room_id, UUID) else UUID(str(room_id))


def _key(room_id, tips, scope: str, strategy: str | None) -> tuple[str, str, str, str, str] | None:
    if not tips or len(tips) != 2 or not all(tips):
        return None
    return (str(room_id), str(tips[0]), str(tips[1]), scope, strategy or "")


def _remember(room_id, tips, scope: str, strategy: str | None) -> None:
    key = _key(room_id, tips, scope, strategy)
    if key is None:
        return
    now = time.monotonic()
    for k in [k for k, at in _verified.items() if now - at > _VERIFIED_TTL_S]:
        _verified.pop(k, None)
    _verified[key] = now


def _was_verified(room_id, tips, scope: str, strategy: str | None) -> bool:
    key = _key(room_id, tips, scope, strategy)
    at = _verified.get(key) if key else None
    return at is not None and time.monotonic() - at <= _VERIFIED_TTL_S


def reset_verified_cache() -> None:
    """Tests only."""
    _verified.clear()


def failure_tail(checks: dict[str, Any], limit: int = _TAIL_CHARS) -> str:
    """The failing checks with the end of their output, for an event and a brief."""
    parts: list[str] = []
    if checks.get("error"):
        parts.append(str(checks["error"]))
    for r in checks.get("results") or []:
        if r.get("exit_code", 0) != 0 or r.get("timed_out"):
            head = f"[{r.get('name')}] exit={r.get('exit_code')}"
            if r.get("timed_out"):
                head += " (timed out)"
            parts.append(f"{head}\n{(r.get('tail') or '').strip()}")
    return "\n\n".join(parts)[-limit:]


def failed_check_names(checks: dict[str, Any]) -> list[str]:
    return [
        str(r.get("name"))
        for r in checks.get("results") or []
        if r.get("exit_code", 0) != 0 or r.get("timed_out")
    ]


def _summary(checks: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {k: r.get(k) for k in ("name", "exit_code", "timed_out")}
        for r in checks.get("results") or []
    ]


async def _ci_provider(room_id, db) -> str | None:
    """The room's ``ci_provider``; ``None`` when the room cannot be read."""
    from app.core.room_git_flow import _load_room, get_flow_config

    try:
        room = await _load_room(room_id, db)
    except Exception:  # noqa: BLE001 — reported as "unavailable" by the caller
        logger.warning("merge_checks: could not read room %s", room_id, exc_info=True)
        return None
    return getattr(get_flow_config(room), "ci_provider", None) if room is not None else None


def _strategy_kwargs(strategy: str | None) -> dict[str, Any]:
    """``merge_workspace_branch`` arguments for an ``-X`` strategy (the legacy
    ``theirs`` flag for none / theirs, as the merge paths always passed it)."""
    if strategy == "ours":
        return {"strategy": "ours"}
    return {"theirs": strategy == "theirs"}


async def preview_checks(
    room_id: "UUID | str",
    db,
    *,
    branch: str,
    target: str,
    scope: str,
    strategy: Literal["ours", "theirs"] | None = None,
) -> dict[str, Any]:
    """Run the checks on ``branch → target`` without merging.

    Returns ``{status, scope, tips, checks, preview}`` with ``status`` one of
    ``passed | failed | not_declared | conflict | unavailable``. A pass is
    remembered for these tips (see the module doc).
    """
    from app.core import workspaced_client as wsd
    from app.core.room_git_flow import _mask_check_run, _resolve_checks_env

    env, secrets = await _resolve_checks_env(room_id, db, scope)
    try:
        out = await wsd.merge_preview_checks(
            str(room_id), branch, target, scope=scope, strategy=strategy, env=env or None,
        )
    except Exception as exc:  # noqa: BLE001 — fail-open, reported in the result
        logger.warning("merge_checks: preview of %s → %s in room %s failed: %s", branch, target, room_id, exc)
        return {"status": UNAVAILABLE, "scope": scope, "error": str(exc)[:500], "tips": None, "checks": None}

    preview = out.get("preview") or {}
    tips = preview.get("tips")
    base = {"scope": scope, "tips": tips, "preview": {
        k: preview.get(k) for k in ("sha", "tree", "conflict", "already_merged", "busy", "stderr")
    }}
    if preview.get("conflict"):
        return {**base, "status": CONFLICT, "checks": None, "conflict_files": preview.get("conflict_files") or []}
    if preview.get("already_merged"):
        return {**base, "status": NOT_DECLARED, "checks": None, "already_merged": True}
    if not preview.get("ok") or out.get("checks") is None:
        return {
            **base, "status": UNAVAILABLE, "checks": None,
            "busy": bool(preview.get("busy")),
            "error": (preview.get("stderr") or "the merge preview did not run")[:500],
        }

    checks = _mask_check_run(dict(out["checks"]), secrets)
    if not checks.get("ran"):
        return {**base, "status": NOT_DECLARED, "checks": checks}
    if checks.get("passed"):
        _remember(room_id, tips, scope, strategy)
        return {**base, "status": PASSED, "checks": checks}
    return {**base, "status": FAILED, "checks": checks}


async def merge_with_checks(
    room_id: "UUID | str",
    db,
    *,
    branch: str,
    target: str,
    message: str | None,
    strategy: Literal["ours", "theirs"] | None,
    scope: str,
    task=None,
    goal=None,
    force: bool = False,
    run_checks: bool = True,
    working_branch: str | None = None,
    ci_provider: str | None = None,
) -> dict[str, Any]:
    """``merge_workspace_branch`` with the room's checks on the merge result.

    Only a merge into the working branch is checked; anything else is a plain
    merge. Returns the merge result plus ``merge_checks`` (``status``,
    ``scope``, …). When the checks fail nothing is merged and the result is
    ``{ok: False, conflict: True, checks_failed: True, …}`` — callers already
    hold a conflicting branch for review, which is exactly what is wanted here;
    ``task`` / ``goal`` (the subject) is marked with ``divergence_kind =
    "checks_failed"`` and ``MERGE_CHECKS_FAILED`` is emitted.

    ``working_branch`` / ``ci_provider`` save a room read when the caller has
    the flow config at hand.
    """
    from app.core import workspaced_client as wsd

    async def _plain(status: str, **extra: Any) -> dict[str, Any]:
        result = await wsd.merge_workspace_branch(
            str(room_id), branch, message=message, target=target, **_strategy_kwargs(strategy),
        )
        return {**result, "merge_checks": {"status": status, "scope": scope, **extra}}

    from app.core.room_git_flow import _working_branch

    if not run_checks:
        return await _plain(SKIPPED)
    if working_branch is None:
        try:
            working_branch = await _working_branch(room_id, db)
        except Exception:  # noqa: BLE001 — fail-open, reported in the result
            logger.warning("merge_checks: no working branch for room %s", room_id, exc_info=True)
            return await _plain(UNAVAILABLE, error="the room could not be read")
    if target != working_branch:
        return await _plain(SKIPPED)
    if ci_provider is None:
        ci_provider = await _ci_provider(room_id, db)
    if ci_provider is None:
        return await _plain(UNAVAILABLE, error="the room could not be read")
    if ci_provider == "none":
        return await _plain(NOT_DECLARED, reason="ci_provider_none")
    if force:
        result = await _plain(FORCED)
        if result.get("ok"):
            await _emit_bypassed(room_id, db, branch=branch, target=target, scope=scope, task=task, goal=goal)
        return result

    # A pass for exactly these tips is still fresh (a goal review checked
    # ``working + goal`` a moment ago): merge what was checked, nothing to rerun.
    tips = await _current_tips(room_id, branch, target)
    if tips and _was_verified(room_id, tips, scope, strategy):
        result = await wsd.merge_workspace_branch(
            str(room_id), branch, message=message, target=target, **_strategy_kwargs(strategy),
            expected_tips=tips,
        )
        if not result.get("stale"):
            return {**result, "merge_checks": {"status": PASSED, "scope": scope, "cached": True}}

    outcome: dict[str, Any] = {}
    for attempt in range(_MAX_ATTEMPTS):
        outcome = await preview_checks(
            room_id, db, branch=branch, target=target, scope=scope, strategy=strategy,
        )
        status = outcome["status"]
        mc = {k: outcome.get(k) for k in ("status", "scope")}
        if status == CONFLICT:
            # The real merge would stop on the same conflict: let it, so the
            # callers' conflict handling (abort, GIT_CONFLICT, review) runs as before.
            return await _plain(CONFLICT)
        if status == UNAVAILABLE:
            if outcome.get("busy"):
                return {"ok": False, "busy": True, "conflict": False,
                        "stderr": "the working tree is busy, try again", "merge_checks": mc}
            return await _plain(UNAVAILABLE, error=outcome.get("error"))
        if status == NOT_DECLARED:
            return await _plain(NOT_DECLARED)
        if status == FAILED:
            checks = outcome.get("checks") or {}
            await mark_checks_failed(
                room_id, db, task=task, goal=goal, branch=branch, target=target, scope=scope,
                checks=checks, tips=outcome.get("tips"),
            )
            return {
                "ok": False, "conflict": True, "checks_failed": True,
                "stdout": "", "stderr": f"checks failed on the merge result of {branch} → {target}:\n"
                + failure_tail(checks, 600),
                "sha": None,
                "merge_checks": {**mc, "failed": failed_check_names(checks), "results": _summary(checks)},
            }

        # PASSED: merge exactly what was checked.
        result = await wsd.merge_workspace_branch(
            str(room_id), branch, message=message, target=target, **_strategy_kwargs(strategy),
            expected_tips=tuple(outcome["tips"]),
        )
        if result.get("stale") and attempt + 1 < _MAX_ATTEMPTS:
            logger.info("merge_checks: %s or %s moved during the checks — checking again", branch, target)
            continue
        if result.get("stale"):
            return {**result, "conflict": False,
                    "stderr": f"{target} or {branch} kept moving while the checks ran — try again",
                    "merge_checks": mc}
        return {**result, "merge_checks": {**mc, "results": _summary(outcome.get("checks") or {})}}
    return {"ok": False, "conflict": False, "stderr": "merge checks did not settle",
            "merge_checks": {"status": outcome.get("status"), "scope": scope}}


async def _current_tips(room_id, branch: str, target: str) -> tuple[str, str] | None:
    """``(target sha, branch sha)`` from one branch listing, or ``None``."""
    from app.core import workspaced_client as wsd

    try:
        listing = await wsd.list_workspace_branches(str(room_id), {})
    except Exception:  # noqa: BLE001 — no shortcut then
        return None
    shas = {b.get("name"): b.get("sha") for b in listing or []}
    if shas.get(target) and shas.get(branch):
        return (shas[target], shas[branch])
    return None


async def mark_checks_failed(
    room_id: "UUID | str", db, *, task=None, goal=None, branch: str, target: str, scope: str,
    checks: dict[str, Any], tips=None,
) -> None:
    """Park the subject for the divergence review and emit ``MERGE_CHECKS_FAILED``."""
    from app.core.events import emit_event

    rid = _rid(room_id)
    subject = task if task is not None else goal
    if subject is not None:
        state = getattr(subject, "divergence_state", None)
        # A review of another kind (a conflict) no longer describes the branch:
        # back to "detected" so the next review reads the failed checks. A review
        # of this very kind stays; one in flight is left alone.
        if state != "reviewing" and (state != "reviewed" or not is_checks_failed(subject)):
            subject.divergence_state = "detected"
        subject.divergence_kind = KIND_CHECKS_FAILED
        db.add(subject)
        await db.flush()

    failed = failed_check_names(checks)
    tail = failure_tail(checks)
    what = (
        f"task '{task.title}'" if task is not None
        else f"goal '{goal.title}'" if goal is not None
        else f"branch {branch}"
    )
    meta: dict[str, Any] = {
        "branch": branch, "target": target, "scope": scope, "kind": KIND_CHECKS_FAILED,
        "failed_checks": failed, "results": _summary(checks), "tail": tail,
        "tips": list(tips) if tips else None,
    }
    if task is not None:
        meta["task_id"] = str(task.id)
    if goal is not None:
        meta.update(subject="goal", goal_id=str(goal.id))
    await emit_event(
        room_id=rid,
        event_type=CHECKS_FAILED_EVENT,
        content=(
            f"Nothing was merged: {branch} merges into {target} without a conflict, but "
            f"{', '.join(failed) or 'the checks'} fail on the result ({what}). "
            "Open the divergence review of the branch in the Git panel."
        ),
        db=db,
        task_id=getattr(task, "id", None),
        metadata=meta,
    )


async def _emit_bypassed(room_id, db, *, branch: str, target: str, scope: str, task=None, goal=None) -> None:
    from app.core.events import emit_event

    meta: dict[str, Any] = {"branch": branch, "target": target, "scope": scope}
    if task is not None:
        meta["task_id"] = str(task.id)
    if goal is not None:
        meta.update(subject="goal", goal_id=str(goal.id))
    await emit_event(
        room_id=_rid(room_id),
        event_type=CHECKS_BYPASSED_EVENT,
        content=f"{branch} was merged into {target} without the checks on the merge result (forced).",
        db=db,
        task_id=getattr(task, "id", None),
        metadata=meta,
    )


async def latest_checks_failure(db, *, task_id=None, goal_id=None):
    """The most recent ``MERGE_CHECKS_FAILED`` event of a task or a goal, or ``None``."""
    from sqlalchemy.future import select

    from app.models.message import Message

    q = select(Message).where(Message.event_type == CHECKS_FAILED_EVENT)
    if task_id is not None:
        q = q.where(Message.task_id == task_id)
    elif goal_id is not None:
        q = q.where(Message.event_metadata["goal_id"].as_string() == str(goal_id))
    else:
        return None
    return (await db.execute(q.order_by(Message.timestamp.desc()).limit(1))).scalars().first()


def is_checks_failed(subject) -> bool:
    return getattr(subject, "divergence_kind", None) == KIND_CHECKS_FAILED


def mark_conflict(subject) -> None:
    """A textual conflict replaces whatever kind the open divergence had."""
    if subject is not None:
        subject.divergence_kind = KIND_CONFLICT
