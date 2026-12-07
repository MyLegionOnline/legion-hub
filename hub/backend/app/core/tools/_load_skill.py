"""load_skill — read one skill's instructions on demand.

internal design notes E1 (R13).  With ``SKILLS_ON_DEMAND`` on,
the system prompt lists skills by name and one line; this tool returns the
SKILL.md body and its bundled-files manifest as an ordinary tool result, so
compaction treats it like any other result.

A second call for a skill whose body is still in the context answers briefly.
The "loaded" mark lives in ``Session.context_state['loaded_skills']``; the
context assembler clears it when compaction drops the body
(``context_assembler._evicted_skills``), and ``reload=true`` always resends.
"""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID

from app.core.skills import (
    LOAD_SKILL,
    load_skill_text,
    session_is_cm,
    skills_on_demand_enabled,
    visible_skills,
)
from app.core.tools.registry import REGISTRY, Tool, ToolContext

#: A skill body larger than this is cut (the largest on dev, 2026-12-05: ~104k).
_MAX_SKILL_CHARS = 120_000
_STATE_KEY = "loaded_skills"


async def _session_and_agent(ctx: ToolContext) -> tuple[Any, Optional[Any]]:
    from app.models.agent import Agent
    from app.models.session import Session

    session = await ctx.db.get(Session, ctx.session_id)
    agent_id: Optional[UUID] = ctx.actor_agent_id
    if agent_id is None and session is not None:
        agent_id = getattr(session, "agent_id", None) or getattr(session, "chat_master_agent_id", None)
    agent = await ctx.db.get(Agent, agent_id) if agent_id is not None else None
    return session, agent


class LoadSkillTool(Tool):
    name = LOAD_SKILL
    description = (
        "Load a skill listed in your Skills section: returns its instructions (SKILL.md) and, "
        "when it has files, where they are on disk. Call it before doing work the skill "
        "covers. A loaded skill stays loaded for this session; pass reload=true only if its "
        "text is no longer in your context."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Skill name exactly as listed in the Skills section."},
            "reload": {"type": "boolean", "description": "Resend the text even if already loaded."},
        },
        "required": ["name"],
    }
    roles = frozenset({"agent", "cm"})
    requires_container = False
    mutating = False
    # The index in the prompt points here: an agent with a tools_allowed list
    # must still be able to read the skills its owner assigned.
    always_offered = True

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.core.context_observations import load_context_state, save_context_state

        name = str((tool_input or {}).get("name") or "").strip()
        reload = bool((tool_input or {}).get("reload"))
        session, agent = await _session_and_agent(ctx)
        if agent is None:
            return "Error: load_skill is not available in this context (no agent)."
        cm = session_is_cm(session)
        if not name:
            return "Error: pass name=<skill name> from your Skills section."

        text = await load_skill_text(agent, name, ctx.db, cm=cm)
        if text is None:
            names = [skill.name for skill in await visible_skills(agent, ctx.db, cm=cm)]
            listed = ", ".join(names) if names else "none"
            return f"Error: unknown skill {name!r}. Skills you can load: {listed}."
        skill_name = text.splitlines()[0].split(": ", 1)[-1].strip()

        state = await load_context_state(ctx.db, ctx.session_id) if session is not None else {}
        loaded = state.get(_STATE_KEY) if isinstance(state.get(_STATE_KEY), list) else []
        if skill_name in loaded and not reload:
            return (
                f"Skill {skill_name!r} is already loaded in this session — follow its "
                "instructions above. If they are no longer in your context, call "
                f"load_skill(name={skill_name!r}, reload=true)."
            )
        if session is not None and skill_name not in loaded:
            state[_STATE_KEY] = [*loaded, skill_name]
            await save_context_state(ctx.db, ctx.session_id, state)

        if len(text) > _MAX_SKILL_CHARS:
            text = text[:_MAX_SKILL_CHARS] + f"\n[...skill text truncated at {_MAX_SKILL_CHARS} chars]"
        return text


async def forget_loaded_skills(db: Any, session_id: UUID, names: list[str]) -> bool:
    """Drop *names* from the session's loaded set (compaction removed them)."""
    from app.core.context_observations import load_context_state, save_context_state

    if not names:
        return False
    state = await load_context_state(db, session_id)
    loaded = state.get(_STATE_KEY)
    if not isinstance(loaded, list):
        return False
    remaining = [name for name in loaded if name not in set(names)]
    if remaining == loaded:
        return False
    state[_STATE_KEY] = remaining
    await save_context_state(db, session_id, state)
    return True


if skills_on_demand_enabled():
    REGISTRY.register(LoadSkillTool())
