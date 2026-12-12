"""git_* — ChatMaster looks after the room's branches with Legion's own actions.

internal design notes E4. Three ChatMaster tools in the
``git`` offer group (behind ``load_tools`` in a ChatMaster dialogue):

* ``git_branches_status`` — the branch tree the person sees in the Git panel,
  with the reason behind every mark, plus what a cleanup would delete.
* ``git_cleanup_merged`` — dry run by default; with ``apply`` the person is
  asked on a card, then the merged branches are deleted (tag-backed).
* ``git_merge_branch`` — merge one branch the way the panel's merge button
  does (Gate 1 approval, goal gate, direct fold, plain merge), after the
  person's yes on a card. Never bash.
* ``git_repair_branches`` — E7: clear stale goal branch records, reconcile
  every divergence with git and report what still needs the person (the same
  report lands in the chat as a card). Deletes nothing.

Dialogue-only (registry ``DIALOGUE_ONLY_TOOLS``): a reviewing ChatMaster inside
a task session does not delete or merge branches.
"""
from __future__ import annotations

from typing import Any

from app.core.tools.registry import REGISTRY, Tool, ToolContext, release_tool_db

GIT_GROUP = "git"
GIT_TOOL_NAMES = frozenset({
    "git_branches_status", "git_cleanup_merged", "git_merge_branch", "git_repair_branches",
})


async def _ask(ctx: ToolContext, *, header: str, lines: list[str], allow: str, deny: str) -> bool:
    from app.core.deploy_publish import _ask_person

    # The card may wait minutes: do not hold the loop's pool connection meanwhile.
    await release_tool_db(ctx, reason=header)
    return await _ask_person(
        ctx.db, room_id=ctx.room_id, session_id=ctx.session_id,
        header=header, lines=lines, allow=allow, deny=deny,
    )


class _GitTool(Tool):
    roles = frozenset({"cm"})
    offer_group = GIT_GROUP
    requires_container = False


class GitBranchesStatusTool(_GitTool):
    name = "git_branches_status"
    description = (
        "Show the room's branch tree as the person sees it in the Git panel: each branch with its "
        "base, ahead/behind, task or goal, and why it is marked (merged, diverged, ready to merge, "
        "base deleted), open gates, and which merged branches a cleanup would delete or keep."
    )
    input_schema: dict[str, Any] = {"type": "object", "properties": {}}
    mutating = False

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.api.v1.git import build_git_state
        from app.core import branch_cleanup

        state = await build_git_state(ctx.room_id, ctx.db)
        plan = await branch_cleanup.plan_cleanup(ctx.room_id, ctx.db)
        return branch_cleanup.format_status(state, plan)


class GitCleanupMergedTool(_GitTool):
    name = "git_cleanup_merged"
    description = (
        "Delete local branches whose work is already merged (into their base or the working "
        "branch). Without apply it is a dry run: it lists what would go and what stays, and why. "
        "With apply=true the person approves on a card first; each branch is checked again, "
        "backed up under refs/legion/trash/ and deleted. Never touches main, the working branch, "
        "live sessions, unfinished tasks, active goals or the remote. Use this instead of asking an "
        "agent to delete branches."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "apply": {
                "type": "boolean",
                "description": "false (default): dry run. true: ask the person, then delete.",
            },
            "names": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Delete only these branches from the dry run's list.",
            },
        },
    }
    mutating = True

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.core import branch_cleanup

        tool_input = tool_input or {}
        names = tool_input.get("names")
        if names is not None and not isinstance(names, list):
            return "Error: names must be a list of branch names."
        names = [str(n).strip() for n in names] if names else None

        plan = await branch_cleanup.plan_cleanup(ctx.room_id, ctx.db)
        if not plan["ok"]:
            return f"Error: {plan.get('error') or 'could not read the branches'}"
        candidates = [c for c in plan["candidates"] if names is None or c["name"] in names]
        skipped = plan["skipped"]

        def _label(c: dict[str, Any]) -> str:
            title = f" ('{c['title'][:60]}')" if c.get("title") else ""
            return f"{c['name']}{title} — in {c['merged_into']}"

        if not tool_input.get("apply"):
            lines = []
            if candidates:
                lines.append("Would delete (work already merged):")
                lines.extend(f"- {_label(c)}" for c in candidates)
            else:
                lines.append("Nothing to delete: no merged branch is free to go.")
            if skipped:
                lines.append("Merged but kept:")
                lines.extend(f"- {s['name']} — {s['reason']}" for s in skipped)
            if candidates:
                lines.append(
                    "Tell the person what would go; call again with apply=true to ask them on a card."
                )
            return "\n".join(lines)

        if not candidates:
            return "Nothing to delete: no merged branch is free to go. Nothing was changed."
        approved = await _ask(
            ctx,
            header="Clean up merged branches",
            lines=[
                "ChatMaster wants to delete these local branches; their work is already merged:",
                *(f"• {_label(c)}" for c in candidates),
                "Each branch is backed up under refs/legion/trash/. The remote is not touched.",
            ],
            allow=f"Delete {len(candidates)} branch(es).",
            deny="Keep them. Nothing is deleted.",
        )
        if not approved:
            return (
                "The person did not approve the cleanup. Nothing was deleted. "
                "Do not retry unless they ask."
            )
        try:
            res = await branch_cleanup.apply_cleanup(
                ctx.room_id, ctx.db, names=[c["name"] for c in candidates],
                actor_user_id=ctx.mcp_user_id, via="chatmaster",
            )
        except branch_cleanup.BranchActionError as exc:
            return f"Error: {exc}"
        lines = [f"Deleted: {', '.join(res['deleted']) or 'nothing'}."]
        if res.get("kept"):
            lines.append(
                "Kept: " + "; ".join(f"{k['name']} ({k['reason']})" for k in res["kept"]) + "."
            )
        lines.append("Backups are under refs/legion/trash/.")
        return " ".join(lines)


class GitMergeBranchTool(_GitTool):
    name = "git_merge_branch"
    description = (
        "Merge one branch the way the Git panel's merge button does: a task waiting for review is "
        "approved and merged, a goal goes through its review gate, a finished task or goal is folded "
        "into its base, a loose branch into the working branch. The person approves on a card "
        "first. Refused for a diverged branch (that needs the divergence review), an unfinished "
        "task or an active goal. Use this instead of asking an agent to merge branches."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "The branch, e.g. task/1a2b3c4d."}},
        "required": ["name"],
    }
    mutating = True

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.core import branch_cleanup

        name = str((tool_input or {}).get("name") or "").strip()
        if not name:
            return "Error: name is required, e.g. task/1a2b3c4d."
        state, node = await branch_cleanup.find_node(ctx.room_id, name, ctx.db)
        if node is None:
            return f"Error: no branch '{name}' in this room. See git_branches_status."
        refusal = branch_cleanup.merge_refusal(node, state)
        if refusal:
            return f"Error: not merged — {refusal}"

        target = node.base or state.flow.working_branch
        title = f" ('{node.entity.title[:80]}')" if node.entity is not None and node.entity.title else ""
        approved = await _ask(
            ctx,
            header="Merge branch",
            lines=[
                f"ChatMaster wants to merge {name}{title} into {target}.",
                "It goes through the same path as the merge button in the Git panel.",
            ],
            allow=f"Merge {name} now.",
            deny="Do not merge. Nothing changes.",
        )
        if not approved:
            return "The person did not approve the merge. Nothing changed. Do not retry unless they ask."
        try:
            res = await branch_cleanup.merge_branch(ctx.room_id, name, ctx.db, user_id=ctx.mcp_user_id)
        except branch_cleanup.BranchActionError as exc:
            return f"Error: not merged — {exc}"
        return res.get("detail") or f"Merged {name}."


class GitRepairBranchesTool(_GitTool):
    name = "git_repair_branches"
    description = (
        "Repair a room whose branches are tangled (branches without a base, stale 'diverged' marks, "
        "goal branches that no longer exist): clears stale goal branch records, checks every open "
        "divergence against git, and reports which merged branches may be deleted and which "
        "branches need the person's review. Deletes nothing; the same report appears in the chat "
        "as a card. Use it when the Git panel looks wrong, instead of asking an agent to fix git. "
        "dry_run=true returns the report only: nothing is changed and no card is posted."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "dry_run": {
                "type": "boolean",
                "description": "Report what the repair would fix, change nothing.",
            },
        },
    }
    mutating = True

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.core.branch_repair import format_report, repair_branches

        res = await repair_branches(
            ctx.room_id, ctx.db, actor_user_id=ctx.mcp_user_id, via="chatmaster",
            dry_run=bool(tool_input.get("dry_run")),
        )
        return format_report(res)


REGISTRY.register(GitBranchesStatusTool())
REGISTRY.register(GitCleanupMergedTool())
REGISTRY.register(GitMergeBranchTool())
REGISTRY.register(GitRepairBranchesTool())
