"""write_file tool — agent only, auto-commits to the task branch."""
from __future__ import annotations

from typing import Any

from app.core.tools.registry import REGISTRY, Tool, ToolContext


def main_protected_error(
    path: str, task_id: Any, working_branch: str = "dev", branch: str = "main",
) -> str:
    """Tool result for a write that ``workspaced`` would not commit on ``branch``.

    ``main`` is protected for every agent; in a task the room's working branch
    is too (internal design notes E5). The file is already
    on disk; only the auto-commit was refused. The agent can recover by itself
    once it knows which branch to go back to.
    """
    if task_id:
        from app.core.room_git_flow import task_branch_name

        switch = f"run `git checkout {task_branch_name(task_id)}` (the change carries over)"
    else:
        switch = (
            f"check out your working branch (`{working_branch}` or your task branch; "
            "the change carries over)"
        )
    if branch == "main":
        why = "the workspace is on `main`, and agents never commit to main"
        tail = "Do not commit to main with git either."
    else:
        why = (
            f"the workspace is on `{branch}`, and in a task only Legion changes it, "
            "when it merges your task branch"
        )
        tail = f"Do not commit to `{branch}` with git either."
    return (
        f"Error: {path} was written to disk but not committed: {why}. "
        f"To recover, {switch}, then repeat this call so it is committed there. {tail}"
    )


async def task_protected_kw(ctx: Any) -> dict[str, Any]:
    """``protected_branches`` for an agent's file write in a task (E5): the
    room's working branch. Empty outside a task."""
    if not getattr(ctx, "task_id", None) or ctx.room_id is None or ctx.db is None:
        return {}
    from app.core.room_git_flow import room_working_branch

    return {"protected_branches": [await room_working_branch(ctx.room_id, ctx.db)]}


class WriteFileTool(Tool):
    name = "write_file"
    description = (
        "Write content to a file in the workspace (creates or overwrites). "
        "The current directory is the workspace root; use workspace-relative paths. "
        "Legacy /workspace/... paths are accepted and normalized once. "
        "Auto-commits to the current task branch."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Workspace-relative path.",
            },
            "content": {
                "type": "string",
                "description": "UTF-8 text.",
            },
        },
        "required": ["path", "content"],
    }
    roles: frozenset[str] = frozenset({"agent"})
    requires_container: bool = False
    mutating: bool = True

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        import logging

        from app.core import workspace_fs as wfs
        from app.core import workspaced_client as wsd

        raw_path = str(tool_input.get("path") or "").strip()
        content = tool_input.get("content", "")
        if not raw_path:
            return "Error: path is required"
        try:
            path = wfs.normalize_workspace_path(raw_path)
        except ValueError as exc:
            return f"Error: invalid path: {exc}"
        boundary_path = wfs.normalize_ws_path(path)
        # internal design notes §5.3 (T3): no new files at the files quota.
        from app.core.room_storage import room_storage_refusal

        if ctx.room_id is not None and ctx.db is not None:
            refusal = await room_storage_refusal(ctx.room_id, ctx.db)
            if refusal is not None:
                return f"Error: {refusal}"
        from app.core.tools.registry import ctx_tree

        tree = await ctx_tree(ctx)
        if ctx.task_id and not tree:
            # A gate merge may have moved the shared checkout off this task's
            # branch; the commit below must land on task/<id> regardless.
            # (A task with its own worktree needs no pin: nobody moves its HEAD.)
            from app.core.room_git_flow import pin_task_head

            await pin_task_head(ctx.room_id, ctx.task_id, ctx.db)
        task_ref = f" (task/{ctx.task_id})" if ctx.task_id else ""
        commit_msg = f"session:{ctx.session_id}: write {boundary_path}{task_ref}"
        try:
            await wsd.write_workspace_file(
                str(ctx.room_id), boundary_path, content, commit_message=commit_msg,
                **await task_protected_kw(ctx),
                **({"tree": tree} if tree else {}),
            )
        except wsd.WorkspaceBranchProtectedError as exc:
            from app.core.room_git_flow import room_working_branch

            return main_protected_error(
                path, ctx.task_id, await room_working_branch(ctx.room_id, ctx.db),
                branch=getattr(exc, "branch", "main"),
            )
        try:
            from app.core.context_observations import invalidate_path
            await invalidate_path(ctx.db, ctx.room_id, path)
        except Exception:
            # Artifact invalidation must not hide a successful workspace write.
            pass
        try:
            from app.core.tools._repo_map import invalidate_repo_map_path
            invalidate_repo_map_path(
                f"{ctx.room_id}:{tree}" if tree else str(ctx.room_id), path
            )
        except Exception:
            pass
        # Stage 6: no repofile metadata sync — the volume is the single
        # source of truth and the snapshot reflects this write on the next read.
        return f"Written: {path} ({len(content)} chars)"


REGISTRY.register(WriteFileTool())
