"""find_file tool — locate a file by name or glob pattern in the workspace (agent only).

Strategy:
1. If workspace container is running → exec `rg --files -g <name> <dir>`
   (skips .gitignore'd trees such as node_modules, and .git)
2. Fallback: walk workspace tree via file API, fnmatch on basename
"""
from __future__ import annotations

import asyncio
import fnmatch
from typing import Any

from app.core.tools.registry import REGISTRY, Tool, ToolContext, _truncate

_MAX_RESULTS = 10


class FindFileTool(Tool):
    name = "find_file"
    description = (
        "Find a file by name or glob pattern in the workspace. "
        "Use this BEFORE read_file whenever you are not 100% sure of the exact path. "
        "The workspace root is the current directory; returns canonical relative paths "
        "(up to 10 results)."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Filename or glob, e.g. 'schema.prisma'.",
            },
            "dir": {
                "type": "string",
                "description": (
                    "Directory to search in (default: workspace root). "
                    "Narrow to a subdir to speed up search."
                ),
            },
        },
        "required": ["name"],
    }
    roles: frozenset[str] = frozenset({"agent"})
    requires_container: bool = False
    mutating: bool = False

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from sqlalchemy.future import select

        from app.core import workspaced_client as wsd
        from app.models.workspace import Workspace

        name = str(tool_input.get("name") or "").strip()
        if not name:
            return "Error: name is required"

        from app.core.path_contract import WorkspacePathError, workspace_absolute_path
        try:
            search_dir = workspace_absolute_path(str(tool_input.get("dir") or ""))
        except WorkspacePathError as exc:
            return f"Error: invalid dir: {exc}"
        rid = str(ctx.room_id)
        from app.core.tools.registry import ctx_tree

        tree = await ctx_tree(ctx)
        if tree:
            # A task's own tree: search there, not in the shared /workspace.
            from app.core.task_trees import tree_container_path

            base = tree_container_path(tree)
            if search_dir.rstrip("/") == "/workspace":
                search_dir = base
            elif search_dir.startswith("/workspace/") and not search_dir.startswith(
                "/workspace/.legion/"
            ):
                search_dir = base + search_dir[len("/workspace"):]

        # Try container exec first
        ws_res = await ctx.db.execute(
            select(Workspace).where(Workspace.room_id == ctx.room_id)
        )
        ws = ws_res.scalar_one_or_none()
        if ws is not None and ws.status == "running":
            result = await _find_in_container(rid, name, search_dir, tree)
            if result is not None:
                return result

        # Fallback: walk workspace tree via file API
        return await _find_fallback(rid, name, tree)


async def _find_in_container(
    rid: str, name: str, search_dir: str, tree: str | None = None
) -> str | None:
    from app.core import workspaced_client as wsd
    from app.core.task_trees import tree_container_path

    cmd = rg_files_command(name, search_dir)
    try:
        result = await asyncio.wait_for(
            wsd.exec_in_workspace(rid, cmd, cwd="/workspace", timeout_sec=15),
            timeout=20,
        )
    except Exception:
        return None

    exit_code = result.get("exit_code", 2)
    stdout = result.get("stdout", "").strip()

    # rg: 0 = found, 1 = none, 2 = error (partial output is still usable).
    if exit_code not in (0, 1) and not (exit_code == 2 and stdout):
        return None  # exec error / no rg → fall back

    if not stdout:
        return f"No files found matching {name!r}"

    lines = stdout.splitlines()
    paths = []
    for raw in lines[:_MAX_RESULTS]:
        value = raw.strip().replace("\\", "/")
        if tree and value.startswith(tree_container_path(tree) + "/"):
            value = value[len(tree_container_path(tree)) + 1 :]
        elif value.startswith("/workspace/"):
            value = value[len("/workspace/") :]
        elif value == "/workspace":
            value = ""
        if value:
            paths.append(value)
    truncated = len(lines) > _MAX_RESULTS
    out = "\n".join(paths)
    if truncated:
        out += f"\n[...showing first {_MAX_RESULTS} results — narrow search with dir= if needed]"
    return _truncate(out)


def rg_files_command(name: str, search_dir: str) -> list[str]:
    """argv listing files named ``name`` under ``search_dir`` with ripgrep.

    No shell: the name and dir go to rg as plain arguments. .gitignore'd trees
    (node_modules, target) are skipped, so the first results are project files.
    """
    from app.core.tools._grep import rg_base_flags

    cmd = ["rg", "--files"] + rg_base_flags() + ["--max-depth", "6"]
    if name != "*":
        # A bare ``*`` whitelist would also match ignored directories.
        cmd += ["-g", name]
    return cmd + ["--", search_dir]


async def _find_fallback(rid: str, name: str, tree: str | None = None) -> str:
    from app.core import workspaced_client as wsd

    entries = await wsd.get_workspace_tree(rid, **({"tree": tree} if tree else {}))
    matches: list[str] = []

    for entry in sorted(entries, key=lambda e: e.get("path", "")):
        fp = entry.get("path", "").lstrip("/")
        if not fp:
            continue
        basename = fp.split("/")[-1]
        if fnmatch.fnmatch(basename, name):
            matches.append(fp)
            if len(matches) >= _MAX_RESULTS:
                break

    if not matches:
        return f"No files found matching {name!r}"

    out = "\n".join(matches)
    if len(matches) >= _MAX_RESULTS:
        out += f"\n[...showing first {_MAX_RESULTS} results — narrow search with dir= if needed]"
    return _truncate(out)


REGISTRY.register(FindFileTool())
