"""internal design notes E5 — an agent in a task does not move
the room's other branches.

The git side (snapshot, rollback, Legion's own merges kept) is covered in
workspaced ``tests/test_branch_hygiene.py``; here: the bash tool wraps a task's
synchronous command in the guard, tells the agent what was rolled back, and
file tools refuse to commit on the working branch in a task.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest

from app.core import ref_guard
from app.core import workspaced_client as wsd
from app.core.tools import REGISTRY, ToolContext


def _ctx(task: bool = True) -> ToolContext:
    ws = MagicMock()
    ws.id = uuid4()
    ws.status = "running"
    ws.network_enabled = True
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()

    def _result(_q):
        r = MagicMock()
        r.scalar_one_or_none = MagicMock(return_value=ws)
        r.scalars.return_value.all.return_value = []
        return r

    db.execute = AsyncMock(side_effect=_result)
    return ToolContext(room_id=uuid4(), session_id=uuid4(), task_id=uuid4() if task else None, db=db)


def _guard(ctx) -> ref_guard.TaskRefGuard:
    return ref_guard.TaskRefGuard(
        room_id=str(ctx.room_id), task_id=str(ctx.task_id),
        task_branch=f"task/{ctx.task_id}", working_branch="dev", tree=None,
    )


_MOVED = {
    "ok": True,
    "moved": ["dev"],
    "backups": [{"branch": "dev", "backup_ref": "refs/legion/trash/dev@1", "sha": "a" * 40,
                 "restored_to": "b" * 40}],
    "head_restored": True,
    "head_backup": None,
    "failed": [],
}


def _patches(ctx, *, restore_result, exec_side_effect=None):
    exec_mock = AsyncMock(
        return_value={"exit_code": 0, "stdout": "merged", "stderr": ""},
        side_effect=exec_side_effect,
    )
    return (
        exec_mock,
        patch("app.core.workspaced_client.exec_in_workspace", new=exec_mock),
        patch("app.core.workspaced_client.get_workspace_generation", new=AsyncMock(return_value=None)),
        patch("app.core.ref_guard.prepare_task_ref_guard", new=AsyncMock(return_value=_guard(ctx))),
        patch("app.core.workspaced_client.git_guard_refs_snapshot",
              new=AsyncMock(return_value={"ok": True, "token": "t1", "refs": {"dev": "b" * 40}})),
        patch("app.core.workspaced_client.git_guard_refs_restore",
              new=AsyncMock(return_value=restore_result)),
        patch("app.core.events.emit_event", new=AsyncMock()),
    )


@pytest.mark.asyncio
async def test_bash_in_task_rolls_back_and_tells_the_agent():
    ctx = _ctx()
    exec_mock, p_exec, p_gen, p_prep, p_snap, p_rest, p_emit = _patches(ctx, restore_result=_MOVED)
    with p_exec, p_gen, p_prep, p_snap as snap, p_rest as rest, p_emit as emit:
        out = await REGISTRY.get("bash").execute(ctx, {"cmd": "git checkout dev && git merge task/x"})

    assert "exit_code: 0" in out
    assert "Error: this command moved `dev`" in out
    assert "refs/legion/trash/dev@1" in out
    assert f"back on `task/{ctx.task_id}`" in out
    snap.assert_awaited_once()
    rest.assert_awaited_once()
    assert rest.await_args.kwargs["task_branch"] == f"task/{ctx.task_id}"
    assert rest.await_args.args[1]["token"] == "t1"
    assert emit.await_args.kwargs["event_type"] == "BRANCH_REFS_RESTORED"
    assert emit.await_args.kwargs["metadata"]["moved"] == ["dev"]


@pytest.mark.asyncio
async def test_bash_in_task_nothing_moved_no_note():
    ctx = _ctx()
    restore = {**_MOVED, "moved": [], "backups": [], "head_restored": False}
    _e, p_exec, p_gen, p_prep, p_snap, p_rest, p_emit = _patches(ctx, restore_result=restore)
    with p_exec, p_gen, p_prep, p_snap, p_rest as rest, p_emit as emit:
        out = await REGISTRY.get("bash").execute(ctx, {"cmd": "git merge dev"})

    rest.assert_awaited_once()
    emit.assert_not_awaited()
    assert "rolled it back" not in out


@pytest.mark.asyncio
async def test_bash_timeout_still_restores():
    ctx = _ctx()
    _e, p_exec, p_gen, p_prep, p_snap, p_rest, p_emit = _patches(
        ctx, restore_result=_MOVED, exec_side_effect=asyncio.TimeoutError(),
    )
    with p_exec, p_gen, p_prep, p_snap, p_rest as rest, p_emit:
        out = await REGISTRY.get("bash").execute(ctx, {"cmd": "git merge task/x"})

    assert out.startswith("Error: execution timed out")
    assert "Error: this command moved `dev`" in out
    rest.assert_awaited_once()


@pytest.mark.asyncio
async def test_bash_install_is_not_guarded():
    ctx = _ctx()
    _e, p_exec, p_gen, p_prep, p_snap, p_rest, p_emit = _patches(ctx, restore_result=_MOVED)
    with p_exec, p_gen, p_prep as prep, p_snap as snap, p_rest as rest, p_emit:
        await REGISTRY.get("bash").execute(ctx, {"cmd": "npm install"})

    prep.assert_not_awaited()
    snap.assert_not_awaited()
    rest.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_guard_outside_a_task():
    assert await ref_guard.prepare_task_ref_guard(_ctx(task=False)) is None


@pytest.mark.asyncio
async def test_busy_snapshot_runs_the_command_unguarded():
    ctx = _ctx()
    guard = _guard(ctx)
    with (
        patch("app.core.workspaced_client.git_guard_refs_snapshot",
              new=AsyncMock(return_value={"ok": False, "busy": True})),
        patch("app.core.workspaced_client.git_guard_refs_restore", new=AsyncMock()) as rest,
    ):
        await ref_guard.snapshot(guard)
        assert await ref_guard.restore(guard) is None
    rest.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_uses_task_branch_and_working_branch():
    ctx = _ctx()
    task = MagicMock()
    task.branch_name = "task/custom"
    res = MagicMock()
    res.scalar_one_or_none = MagicMock(return_value=task)
    ctx.db.execute = AsyncMock(return_value=res)
    with (
        patch("app.core.room_git_flow.room_working_branch", new=AsyncMock(return_value="trunk")),
        patch("app.core.tools.registry.ctx_tree", new=AsyncMock(return_value=None)),
    ):
        guard = await ref_guard.prepare_task_ref_guard(ctx)
    assert guard.task_branch == "task/custom" and guard.working_branch == "trunk"


# ── file tools: no commit on the working branch in a task ────────────────────

def test_client_reads_the_protected_branch():
    request = httpx.Request("PUT", "http://workspaced/workspaces/r/file")
    response = httpx.Response(
        409, json={"detail": "refusing to commit on `dev`: a task's changes reach it only …"},
        request=request,
    )
    with pytest.raises(wsd.WorkspaceBranchProtectedError) as info:
        wsd._raise_if_main_protected(response)
    assert info.value.branch == "dev"
    assert wsd.WorkspaceMainProtectedError is wsd.WorkspaceBranchProtectedError


@pytest.mark.asyncio
async def test_write_file_in_task_protects_working_branch():
    ctx = _ctx()
    request = httpx.Request("PUT", "http://workspaced/workspaces/r/file")
    err = wsd.WorkspaceBranchProtectedError(
        "refusing to commit on `dev`", request=request, response=httpx.Response(409, request=request),
    )
    err.branch = "dev"
    with (
        patch("app.core.room_storage.room_storage_refusal", new=AsyncMock(return_value=None)),
        patch("app.core.room_git_flow.pin_task_head", new=AsyncMock(return_value=None)),
        patch("app.core.room_git_flow.room_working_branch", new=AsyncMock(return_value="dev")),
        patch("app.core.tools.registry.ctx_tree", new=AsyncMock(return_value=None)),
        patch("app.core.workspaced_client.write_workspace_file", new=AsyncMock(side_effect=err)) as write,
    ):
        out = await REGISTRY.get("write_file").execute(ctx, {"path": "a.txt", "content": "x"})

    assert write.await_args.kwargs["protected_branches"] == ["dev"]
    assert "the workspace is on `dev`" in out
    assert f"git checkout task/{ctx.task_id}" in out


@pytest.mark.asyncio
async def test_write_file_outside_task_sends_no_protected_branches():
    ctx = _ctx(task=False)
    with (
        patch("app.core.room_storage.room_storage_refusal", new=AsyncMock(return_value=None)),
        patch("app.core.tools.registry.ctx_tree", new=AsyncMock(return_value=None)),
        patch("app.core.workspaced_client.write_workspace_file", new=AsyncMock(return_value={})) as write,
    ):
        await REGISTRY.get("write_file").execute(ctx, {"path": "a.txt", "content": "x"})

    assert "protected_branches" not in write.await_args.kwargs
