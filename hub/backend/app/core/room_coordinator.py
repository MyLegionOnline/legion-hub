"""Shared helpers for resolving a room's coordinator (ChatMaster).

The triple of config keys (``agent_id`` / ``chat_master_agent_id`` /
``master_agent_id``) that names the ChatMaster used to be read independently in
four files (``api/v1/chat.py``, ``core/chat_master.py``,
``core/plan_session.py`` and the router).  Any drift between those copies
produces exactly the class of bugs that ``internal design notes``
§0.2 was written to close: the router silently borrowing a random agent's
model because it could not find a master its own copy of the keys knew about.

This module owns that triple.  Import it instead of re-reading the keys.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.models.room import Room

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.agent import Agent

logger = logging.getLogger(__name__)


def get_cm_agent_id(room: Room) -> UUID | None:
    """Extract the ChatMaster agent UUID from ``room.coordinator_config``.

    Reads the three historical key names in order of precedence.  Returns
    ``None`` when no master is configured or the value is not a valid UUID —
    callers decide what a missing master means (group rooms treat it as a
    misconfiguration, direct rooms never call this).
    """
    cfg = room.coordinator_config or {}
    raw_id = (
        cfg.get("agent_id")
        or cfg.get("chat_master_agent_id")
        or cfg.get("master_agent_id")
    )
    if raw_id is None:
        return None
    try:
        return UUID(str(raw_id))
    except (ValueError, AttributeError):
        return None


async def direct_room_task_coordinator(
    room: Room, task: Any, db: "AsyncSession"
) -> UUID | None:
    """The coordinator of a task an agent proposed in a direct room, else ``None``.

    internal design notes, R4: a direct room has no
    ChatMaster, so a task created from ``propose_task`` there is reviewed by
    the room's only agent. Nothing is written to ``coordinator_config``: about
    45 places read it, and a direct room must not start behaving like a group
    one. The rule is deliberately narrow — direct room + ``agent_proposed``.
    ``None`` also when the room no longer has exactly one agent.
    """
    from sqlalchemy import select

    from app.models.room import RoomAgentLink
    from app.models.task import TASK_ORIGIN_AGENT_PROPOSED

    if getattr(task, "origin", None) != TASK_ORIGIN_AGENT_PROPOSED:
        return None
    room_type = getattr(getattr(room, "room_type", None), "value", getattr(room, "room_type", None))
    if room_type != "direct":
        return None
    rows = (
        await db.execute(select(RoomAgentLink.agent_id).where(RoomAgentLink.room_id == room.id))
    ).all()
    agent_ids = {row[0] for row in rows}
    return next(iter(agent_ids)) if len(agent_ids) == 1 else None


async def effective_task_coordinator(
    room: Room, task: Any, db: "AsyncSession"
) -> UUID | None:
    """Who coordinates (reviews, merges) *task*: the R4 agent or the room's ChatMaster."""
    direct = await direct_room_task_coordinator(room, task, db)
    return direct if direct is not None else get_cm_agent_id(room)


async def resolve_planner_llm_config(
    room: Room, db: "AsyncSession"
) -> "tuple[Agent | None, dict[str, Any]]":
    """Resolve the (agent, llm_config) the plan decomposer and the dialogue
    digest must run on — ``internal design notes`` §8.1.

    That is the room's ChatMaster agent's own ``llm_config``: decomposition is
    where model quality turns into requirement quality for every executor, so
    neither the executor's model nor a built-in cheap default is acceptable.
    An optional ``coordinator_config["planner_model"]`` override sits on top —
    a string replaces ``model``, a dict is merged — for when the planner should
    be smarter than the ChatMaster itself.

    Returns ``(agent, config)``. ``config`` carries a usable ``model`` key only
    when the ChatMaster is configured with one (or the override supplies it);
    the caller treats a missing ``model`` as ``PLANNER_MODEL_MISSING`` rather
    than falling back to a cheap default.
    """
    from app.models.agent import Agent

    agent_id = get_cm_agent_id(room)
    agent = await db.get(Agent, agent_id) if agent_id is not None else None
    raw = getattr(agent, "llm_config", None) if agent is not None else None
    config: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}

    override = (room.coordinator_config or {}).get("planner_model")
    if isinstance(override, str) and override.strip():
        config["model"] = override.strip()
    elif isinstance(override, dict) and override:
        config = {**config, **override}

    return agent, config
