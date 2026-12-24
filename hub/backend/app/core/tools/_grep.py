"""grep tool — search file contents in the workspace (agent only).

Strategy:
1. If workspace container is running → exec ripgrep (`rg`). Its Rust regex
   dialect matches the Python `re` the pattern was validated with (``a|b``,
   ``(x)?``, ``\\d`` work as written — plain ``grep -e`` is BRE and treated them
   literally), and it skips .gitignore'd trees (node_modules, target, dist),
   ``.git`` and binary files.
2. Otherwise, or when rg rejects the pattern (look-around, backreferences) →
   backend fallback: walk tree via file API, apply re in Python
   (files up to 256 KB).
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

from app.core.context_observations import (
    fingerprint,
    record_observation,
    take_evicted_observation,
)
from app.core.tools.registry import REGISTRY, Tool, ToolContext, _truncate, release_tool_db

_MAX_FILE_BYTES = 256 * 1024
_DEFAULT_MAX = 20
_CONTENT_MAX = 30


class GrepTool(Tool):
    name = "grep"
    description = (
        "Regex search over workspace files — use it BEFORE read_file to find where "
        "something is defined or used."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Regex.",
            },
            "glob": {
                "type": "string",
                "description": "Restrict files, e.g. 'src/**/*.ts'.",
            },
            "output_mode": {
                "type": "string",
                "enum": ["files", "content"],
                "description": "files: paths only; content: file:line: matching lines.",
                "default": "files",
            },
            "max_results": {
                "type": "integer",
                "description": "Default files 20, content 30.",
                "default": _DEFAULT_MAX,
            },
            "path_prefix": {
                "type": "string",
                "description": "Workspace-relative dir/file prefix.",
            },
        },
        "required": ["pattern"],
    }
    roles: frozenset[str] = frozenset({"agent", "cm"})
    requires_container: bool = False
    mutating: bool = False

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from sqlalchemy.future import select

        from app.core import workspaced_client as wsd
        from app.models.workspace import Workspace

        pattern = str(tool_input.get("pattern") or "").strip()
        if not pattern:
            return "Error: pattern is required"

        try:
            compiled = re.compile(pattern, re.MULTILINE)
        except re.error as exc:
            return f"Error: invalid regex — {exc}"

        glob_filter = str(tool_input.get("glob") or "").strip() or None
        output_mode = str(tool_input.get("output_mode") or "files").lower()
        if output_mode not in {"files", "content"}:
            output_mode = "files"
        from app.core.path_contract import (
            WorkspacePathError,
            normalize_workspace_glob,
            normalize_workspace_path,
        )
        try:
            path_prefix = normalize_workspace_path(
                str(tool_input.get("path_prefix") or ""), allow_empty=True
            )
            glob_filter = (
                normalize_workspace_glob(glob_filter) if glob_filter else None
            )
        except WorkspacePathError as exc:
            return f"Error: invalid path: {exc}"
        default_max = _CONTENT_MAX if output_mode == "content" else _DEFAULT_MAX
        max_results = max(1, min(int(tool_input.get("max_results") or default_max), _CONTENT_MAX))
        rid = str(ctx.room_id)

        # Try container exec first
        ws_res = await ctx.db.execute(
            select(Workspace).where(Workspace.room_id == ctx.room_id)
        )
        ws = ws_res.scalar_one_or_none()
        from app.core.tools.registry import ctx_tree

        tree = await ctx_tree(ctx)
        # Up to 30 s in the container, or a file-API walk on the fallback path.
        await release_tool_db(ctx, reason="grep")
        if ws is not None and ws.status == "running":
            result = await _grep_in_container(
                rid, pattern, glob_filter, path_prefix, output_mode, max_results, tree
            )
            if result is not None:
                return await self._with_observation(
                    ctx, result, pattern, glob_filter, output_mode, max_results, path_prefix
                )

        # Fallback: pure-Python grep via file API
        result = await _grep_fallback(
            rid, compiled, pattern, glob_filter, path_prefix, output_mode, max_results, tree
        )
        return await self._with_observation(
            ctx, result, pattern, glob_filter, output_mode, max_results, path_prefix
        )

    async def _with_observation(
        self,
        ctx: ToolContext,
        result: str,
        pattern: str,
        glob_filter: str | None,
        output_mode: str,
        max_results: int,
        path_prefix: str = "",
    ) -> str:
        try:
            observation = await record_observation(
                ctx.db,
                room_id=ctx.room_id,
                session_id=ctx.session_id,
                task_id=ctx.task_id,
                tool_name=self.name,
                canonical_args={
                    "pattern": pattern,
                    "glob": glob_filter,
                    "output_mode": output_mode,
                    "max_results": max_results,
                    "path_prefix": path_prefix or None,
                },
                payload=result,
                source_fingerprint=fingerprint(result),
                metadata={"kind": "search", "pattern": pattern},
            )
            if observation.seen_in_session and not await take_evicted_observation(
                ctx.db, session_id=ctx.session_id, ref=observation.ref
            ):
                from app.core.tools._session_state import (
                    duplicate_escalation_notice,
                    note_duplicate_read,
                )

                key = f"grep:{pattern}:{glob_filter}:{output_mode}:{path_prefix}"
                count = note_duplicate_read(str(ctx.session_id), key)
                subject = f"grep({pattern!r})"
                return duplicate_escalation_notice(subject, count) + observation.receipt()
            visible_rows = [
                line for line in result.splitlines()
                if line and not line.startswith("[") and not line.startswith("No matches")
            ]
            truncated = "[...truncated" in result
            return (
                f"{result}\n[observation_ref={observation.ref} search_ref={observation.ref} "
                f"pattern={pattern!r} total_matches={len(visible_rows)} "
                f"truncated={str(truncated).lower()}]"
            )
        except Exception:
            return result


async def _grep_in_container(
    rid: str,
    pattern: str,
    glob_filter: str | None,
    path_prefix: str,
    output_mode: str,
    max_results: int,
    tree: str | None = None,
) -> str | None:
    """Run ripgrep inside the container. Returns None if exec fails (caller falls back)."""
    from app.core import workspaced_client as wsd
    from app.core.task_trees import tree_container_path

    cmd = rg_command(pattern, glob_filter, path_prefix, output_mode)
    try:
        result = await asyncio.wait_for(
            wsd.exec_in_workspace(
                rid, cmd, cwd=tree_container_path(tree) if tree else "/workspace",
                timeout_sec=30,
            ),
            timeout=35,
        )
    except Exception:
        return None  # fall through to Python fallback

    exit_code = result.get("exit_code", 2)
    stdout = result.get("stdout", "").strip()

    # rg: 0 = matches, 1 = none, 2 = error. An error with output is a partial
    # result (an unreadable file); without output it is a pattern rg rejects
    # (look-around) or a missing rg — the Python fallback handles both.
    if exit_code not in (0, 1) and not (exit_code == 2 and stdout):
        return None

    if not stdout:
        return f"No matches for {pattern!r}"

    rows = stdout.splitlines()
    # Normalize paths emitted by grep to the same workspace-relative contract.
    from app.core.path_contract import normalize_workspace_path
    normalized_rows: list[str] = []
    for row in rows:
        prefix, sep, rest = row.partition(":")
        try:
            candidate = normalize_workspace_path(prefix)
        except ValueError:
            candidate = prefix[2:] if prefix.startswith("./") else prefix
        # --include only sees the file name; enforce the directory part too.
        if glob_filter and not _glob_match(candidate, glob_filter):
            continue
        normalized_rows.append(candidate + (sep + rest if sep else ""))
    rows = normalized_rows
    if not rows:
        return f"No matches for {pattern!r}"

    truncated = False
    if len(rows) > max_results:
        rows = rows[:max_results]
        truncated = True

    if output_mode == "files":
        rows = sorted(set(rows))

    out = "\n".join(rows)
    if truncated:
        out += f"\n[...truncated at {max_results} results]"
    return _truncate(out)


async def _grep_fallback(
    rid: str,
    compiled: re.Pattern,
    pattern: str,
    glob_filter: str | None,
    path_prefix: str,
    output_mode: str,
    max_results: int,
    task_tree: str | None = None,
) -> str:
    """Python-based grep via the workspaced file API (no container needed)."""
    from app.core import workspaced_client as wsd

    tkw = {"tree": task_tree} if task_tree else {}
    tree = await wsd.get_workspace_tree(rid, **tkw)
    matched_files: list[str] = []
    content_lines: list[str] = []
    total = 0

    for entry in sorted(tree, key=lambda e: e.get("path", "")):
        fp = entry.get("path", "").lstrip("/")
        if not fp:
            continue
        if path_prefix and not (fp == path_prefix or fp.startswith(path_prefix.rstrip("/") + "/")):
            continue
        if entry.get("size", 0) > _MAX_FILE_BYTES:
            continue
        if glob_filter and not _glob_match(fp, glob_filter):
            continue

        text = await wsd.read_workspace_file(rid, fp, **tkw)
        if text is None:
            continue
        if text.startswith("data:") and ";base64," in text:
            continue  # skip binary

        file_hit = False
        for lineno, line in enumerate(text.splitlines(), start=1):
            if compiled.search(line):
                if not file_hit:
                    matched_files.append(fp)
                    file_hit = True
                if output_mode == "content":
                    content_lines.append(f"{fp}:{lineno}:{line}")
                total += 1
                if total >= max_results:
                    break
        if total >= max_results:
            break

    if not matched_files:
        return f"No matches for {pattern!r}"

    truncated = total >= max_results
    if output_mode == "files":
        out = "\n".join(matched_files)
    else:
        out = "\n".join(content_lines)

    if truncated:
        out += f"\n[...truncated at {max_results} results]"
    return _truncate(out)


# Always skipped: git internals and other tasks' worktrees (they duplicate the
# room's files when the shared /workspace is searched).
RG_EXCLUDES = ("!.git/", "!.legion/wt/")


def rg_base_flags() -> list[str]:
    """Flags shared by the grep and find_file rg calls.

    ``--hidden`` keeps dot-dirs such as .github searchable (as grep -r did);
    .gitignore still applies, also in a tree without its own .git.
    """
    flags = ["--color", "never", "--hidden", "--no-require-git", "--sort", "path"]
    for g in RG_EXCLUDES:
        flags += ["-g", g]
    return flags


def rg_command(
    pattern: str, glob_filter: str | None, path_prefix: str, output_mode: str
) -> list[str]:
    """argv for the container search. rg always gets an explicit path: with
    none it would read stdin instead of the tree."""
    cmd = ["rg"] + rg_base_flags()
    cmd += ["-l"] if output_mode == "files" else [
        "-n", "--no-heading", "--max-columns", "500", "--max-columns-preview",
    ]
    include = _glob_to_include(glob_filter) if glob_filter else "*"
    if include != "*":
        # Only the file-name part goes to rg; the directory part is checked
        # afterwards with the workspace glob rules (``**`` = any depth). A bare
        # ``*`` is left out: an rg whitelist glob that matches a directory
        # overrides .gitignore and would walk node_modules again.
        cmd += ["-g", include]
    cmd += ["-e", pattern, "--", path_prefix or "."]
    return cmd


def _glob_to_include(glob_pattern: str) -> str:
    """Extract the filename glob component for rg -g.

    '**/*.py'      → '*.py'
    'src/**/*.ts'  → '*.ts'
    '*.json'       → '*.json'
    'src/**'       → '*'   (last segment is a directory wildcard)
    """
    last = glob_pattern.rstrip("/").rsplit("/", 1)[-1]
    return "*" if not last or last == "**" else last


def _glob_match(path: str, pattern: str) -> bool:
    """Match a workspace-relative path against a glob pattern (``**`` = any depth)."""
    from app.core.path_contract import workspace_glob_match

    return workspace_glob_match(path, pattern)


REGISTRY.register(GrepTool())
