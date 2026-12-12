"""internal design notes Stage 2 — pre-merge checks (Gate 1 / Gate 2).

The room declares CI commands under a ``checks`` key in ``.legion/run.json``::

    {"checks": [{"name": "pytest", "command": "pytest -q", "quick": true}]}

``run_checks`` executes them synchronously inside the room container (the
container's own CPU / memory / disk limits already bound the blast radius)
and returns a plain verdict. ``quick`` commands run at Gate 1 (task branch →
the room's working branch, ``dev`` by default); the full set runs at Gate 2
(working branch → ``main``).
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from app.runs import get_checks

logger = logging.getLogger("workspaced.checks")

_TAIL_CHARS = 4000

# exec_fn(cmd: list[str], timeout_sec: int, env: dict[str, str] | None) ->
#   {exit_code, stdout, stderr, timed_out}
ExecFn = Callable[[list[str], int, "dict[str, str] | None"], Awaitable[dict[str, Any]]]


def _tail(text: str) -> str:
    text = text or ""
    return text[-_TAIL_CHARS:]


def _select(checks: list[dict[str, Any]], scope: str) -> list[dict[str, Any]]:
    picked = []
    for chk in checks:
        if not isinstance(chk, dict):
            continue
        command = str(chk.get("command") or "").strip()
        if not command:
            continue
        if scope == "quick" and not bool(chk.get("quick", True)):
            continue
        picked.append(chk)
    return picked


async def run_checks(
    room_id: str,
    scope: str,
    ref: str | None,
    timeout_sec: int,
    *,
    exec_fn: ExecFn,
    env: dict[str, str] | None = None,
    tree: str | None = None,
    checks_from_shared: bool = False,
) -> dict[str, Any]:
    """Run the room's declared checks for ``scope`` ("quick" | "full").

    ``env`` (internal design notes Stage 6) is resolved by the Hub
    backend from Room variables plus each check's declared ``secrets`` names
    and merged into every check's exec — never the ``git checkout`` above it.

    ``tree`` (internal design notes) names a task's own
    worktree: the declared checks are read from it and ``ref`` is ignored — the
    tree already sits on the task's branch, so nothing is checked out. The
    caller's ``exec_fn`` is what runs the commands inside that tree.

    Returns ``{passed, ran, scope, results, error}``. ``ran`` is False when the
    room declared no matching checks — backward-compatible "no CI configured".

    ``checks_from_shared`` (internal design notes E6) reads
    the declared checks from the room's shared tree even though they run in
    ``tree``: a merge preview is checked against what the working branch
    declares, so a branch cannot drop a check on its way in.
    """
    from_tree = tree if tree and not checks_from_shared else None
    checks = _select(get_checks(room_id, tree=from_tree) if from_tree else get_checks(room_id), scope)
    if not checks:
        return {"passed": True, "ran": False, "scope": scope, "results": [], "error": None}

    if ref and not tree:
        checkout = await exec_fn(
            ["bash", "-lc", f"git -c safe.directory='*' checkout {ref!s}"],
            30,
            None,
        )
        if checkout.get("exit_code", 0) != 0:
            return {
                "passed": False,
                "ran": True,
                "scope": scope,
                "results": [],
                "error": f"could not check out {ref!r}: "
                + _tail(checkout.get("stderr") or checkout.get("stdout") or ""),
            }

    results: list[dict[str, Any]] = []
    passed = True
    for chk in checks:
        name = str(chk.get("name") or chk.get("command"))
        command = str(chk["command"]).strip()
        outcome = await exec_fn(["bash", "-lc", command], timeout_sec, env)
        exit_code = int(outcome.get("exit_code", -1))
        timed_out = bool(outcome.get("timed_out", False))
        combined = (outcome.get("stdout") or "") + (outcome.get("stderr") or "")
        results.append(
            {
                "name": name,
                "command": command,
                "exit_code": exit_code,
                "tail": _tail(combined),
                "timed_out": timed_out,
            }
        )
        if exit_code != 0 or timed_out:
            passed = False

    return {"passed": passed, "ran": True, "scope": scope, "results": results, "error": None}


async def run_merge_preview_checks(
    room_id: str,
    branch: str,
    target: str,
    scope: str,
    timeout_sec: int,
    *,
    exec_for_tree: Callable[[str], ExecFn],
    strategy: str | None = None,
    env: dict[str, str] | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """internal design notes E6 — run the checks on the merge result.

    ``git_merge_preview`` gives the commit ``branch → target`` would produce
    (no ref moves); the room's declared checks for ``scope`` run in a throwaway
    detached worktree on it; the tree and the preview ref are dropped after.
    ``exec_for_tree(name)`` returns the ``exec_fn`` that runs a command inside
    that tree.

    Returns ``{preview, checks}``: ``preview`` is ``git_merge_preview``'s answer
    (``tips`` are what the real merge must still find, ``conflict`` /
    ``already_merged`` / ``busy`` mean no checks ran) and ``checks`` the
    ``run_checks`` verdict or ``None``. No declared checks → ``ran: False``
    without building a tree.
    """
    import asyncio

    from app import git_ops

    preview = await asyncio.to_thread(
        git_ops.git_merge_preview, room_id, branch, target, strategy=strategy, message=message,
    )
    if not preview.get("ok") or not preview.get("sha"):
        return {"preview": preview, "checks": None}

    ref = preview.get("ref")
    try:
        if not _select(get_checks(room_id), scope):
            return {
                "preview": preview,
                "checks": {"passed": True, "ran": False, "scope": scope, "results": [], "error": None},
            }
        try:
            built = await asyncio.to_thread(git_ops.preview_tree_add, room_id, preview["id"], preview["sha"])
        except Exception as exc:  # noqa: BLE001 — reported as a check error, never a silent pass
            logger.warning("merge preview tree for room %s failed: %s", room_id, exc)
            return {
                "preview": preview,
                "checks": {
                    "passed": False, "ran": True, "scope": scope, "results": [],
                    "error": f"could not build the merge preview tree: {exc}",
                },
            }
        name = built["tree"]
        try:
            outcome = await run_checks(
                room_id, scope=scope, ref=None, timeout_sec=timeout_sec,
                exec_fn=exec_for_tree(name), env=env, tree=name, checks_from_shared=True,
            )
        finally:
            try:
                await asyncio.to_thread(git_ops.preview_tree_remove, room_id, name)
            except Exception as exc:  # noqa: BLE001 — a stale tree is swept by the next preview
                logger.warning("merge preview tree %s of room %s not removed: %s", name, room_id, exc)
        return {"preview": preview, "checks": outcome}
    finally:
        if ref:
            try:
                await asyncio.to_thread(git_ops.git_drop_merge_preview, room_id, ref)
            except Exception as exc:  # noqa: BLE001 — swept as stale later
                logger.warning("merge preview ref %s of room %s not dropped: %s", ref, room_id, exc)
