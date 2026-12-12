"""ChatMaster pipeline proposals (internal design notes E7, R14).

ChatMaster never saves a template itself: ``pipeline_propose`` checks the spec
with the same validator as the UI and posts a ``PIPELINE_PROPOSED`` card into
the room chat. The person reviews it, binds the roles and presses "Save"
(``POST /rooms/{id}/pipelines/proposals/{message_id}/save``), like a plan from
``propose_plan``.

The card's metadata is the proposal: ``name``, ``description``, the normalized
``spec``, the suggested role → agent binding, ``pipeline_id`` + ``base_version``
when it changes an existing template, ``conditions`` (the nodes with a
``when``, so the card can show which steps run only on a branch) and ``status``
(``pending`` → ``saved`` / ``dismissed``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Optional
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.core.pipelines.spec import validate_spec
from app.models.pipeline import PipelineDef

logger = logging.getLogger(__name__)

PIPELINE_PROPOSED = "PIPELINE_PROPOSED"

PROPOSAL_PENDING = "pending"
PROPOSAL_SAVED = "saved"
PROPOSAL_DISMISSED = "dismissed"

#: A proposal lives in one chat message; a spec this large belongs in the editor.
MAX_PROPOSAL_SPEC_BYTES = 64_000
NAME_MAX = 120


@dataclass
class ProposalResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    message_id: Optional[UUID] = None
    metadata: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors


def node_conditions(spec: Any) -> list[dict[str, str]]:
    """Nodes with a ``when`` in spec order: ``{"node": "repair", "when": "..."}``.

    A group child is named ``group.child``. Used by the proposal card and the
    ChatMaster tools (internal design notes E2).
    """
    out: list[dict[str, str]] = []
    nodes = (spec or {}).get("nodes") if isinstance(spec, dict) else None
    for node in nodes if isinstance(nodes, list) else []:
        if not isinstance(node, dict):
            continue
        key = str(node.get("key") or "")
        if isinstance(node.get("when"), str) and node["when"].strip():
            out.append({"node": key, "when": node["when"].strip()})
        children = node.get("nodes") if node.get("type") == "group" else None
        for child in children if isinstance(children, list) else []:
            if isinstance(child, dict) and isinstance(child.get("when"), str) and child["when"].strip():
                out.append({"node": f"{key}.{child.get('key') or ''}", "when": child["when"].strip()})
    return out


async def room_agents(room_id: UUID, db: AsyncSession) -> list[tuple[UUID, str]]:
    """Agents a role can be bound to: the room's agents except its ChatMaster."""
    from app.models.agent import Agent
    from app.models.room import Room, RoomAgentLink

    room = await db.get(Room, room_id)
    master = str(((room.coordinator_config or {}) if room else {}).get("master_agent_id") or "")
    rows = (
        await db.execute(
            select(Agent.id, Agent.nickname)
            .join(RoomAgentLink, RoomAgentLink.agent_id == Agent.id)
            .where(RoomAgentLink.room_id == room_id)
            .order_by(Agent.nickname)
        )
    ).all()
    return [(agent_id, nickname) for agent_id, nickname in rows if str(agent_id) != master]


def resolve_agent(token: Any, agents: list[tuple[UUID, str]]) -> Optional[UUID]:
    """An agent of *agents* named by id or nickname (``@`` and case ignored)."""
    text = str(token or "").strip().lstrip("@").strip()
    if not text:
        return None
    for agent_id, nickname in agents:
        if str(agent_id) == text:
            return agent_id
    lowered = text.lower()
    for agent_id, nickname in agents:
        if (nickname or "").lower() == lowered:
            return agent_id
    return None


async def find_pipeline(room_id: UUID, ref: Any, db: AsyncSession) -> Optional[PipelineDef]:
    """A live template of the room by id or by name (case ignored)."""
    text = str(ref or "").strip()
    if not text:
        return None
    try:
        pdef = await db.get(PipelineDef, UUID(text))
    except ValueError:
        pdef = None
    if pdef is not None:
        return pdef if pdef.room_id == room_id and pdef.archived_at is None else None
    rows = (
        await db.execute(
            select(PipelineDef).where(
                PipelineDef.room_id == room_id, PipelineDef.archived_at.is_(None),
            )
        )
    ).scalars().all()
    lowered = text.lower()
    return next((p for p in rows if p.name.strip().lower() == lowered), None)


async def propose(
    *,
    room_id: UUID,
    session_id: Optional[UUID],
    spec: Any,
    name: Any,
    description: Any = "",
    roles: Any = None,
    pipeline: Any = None,
    db: AsyncSession,
) -> ProposalResult:
    """Validate a ChatMaster proposal and post its card; nothing is saved."""
    from app.core.events import emit_event

    out = ProposalResult()
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except ValueError as exc:
            out.errors.append(f"spec: not valid JSON ({exc})")
            return out
    result = validate_spec(spec)
    out.warnings = list(result.warnings)
    if not result.ok:
        out.errors = list(result.errors)
        return out
    normalized = result.spec or {}
    if len(json.dumps(normalized, ensure_ascii=False).encode("utf-8")) > MAX_PROPOSAL_SPEC_BYTES:
        out.errors.append(
            f"spec: larger than {MAX_PROPOSAL_SPEC_BYTES // 1000} KB; shorten the prompts "
            "or split the process into two pipelines"
        )
        return out

    pdef: Optional[PipelineDef] = None
    if pipeline not in (None, ""):
        pdef = await find_pipeline(room_id, pipeline, db)
        if pdef is None:
            out.errors.append(f"pipeline: no pipeline {pipeline!r} in this room (see pipeline_list)")
            return out
    title = " ".join(str(name or "").split()) or (pdef.name if pdef else "")
    if not title:
        out.errors.append("name: required for a new pipeline")
        return out
    if len(title) > NAME_MAX:
        out.errors.append(f"name: at most {NAME_MAX} characters")
        return out

    declared = normalized.get("roles") or {}
    agents = await room_agents(room_id, db)
    bound: dict[str, Optional[str]] = {}
    current: dict[str, Optional[UUID]] = {}
    if pdef is not None:
        from app.core.pipelines.runs import bound_roles

        current = await bound_roles(pdef.id, db)
    asked = roles if isinstance(roles, dict) else {}
    for role in sorted(asked):
        if role not in declared:
            out.warnings.append(f"roles.{role}: not a role of this spec, ignored")
    for role in sorted(declared):
        token = asked.get(role)
        agent_id = resolve_agent(token, agents) if token else None
        if token and agent_id is None:
            out.warnings.append(
                f"roles.{role}: no agent {str(token)!r} in this room; the person picks one on the card"
            )
        if agent_id is None and current.get(role) is not None:
            agent_id = current.get(role)
        bound[role] = str(agent_id) if agent_id else None
    unbound = sorted(role for role, agent in bound.items() if agent is None)
    if unbound:
        out.warnings.append(
            "roles without an agent: " + ", ".join(unbound) + " (the person assigns them before saving)"
        )

    metadata = {
        "session_id": str(session_id) if session_id else None,
        "status": PROPOSAL_PENDING,
        "name": title,
        "description": str(description or "").strip(),
        "spec": normalized,
        "roles": bound,
        "conditions": node_conditions(normalized),
        "warnings": out.warnings,
        "pipeline_id": str(pdef.id) if pdef else None,
        "base_version": pdef.current_version if pdef else None,
    }
    verb = "change" if pdef else "new pipeline"
    msg = await emit_event(
        room_id=room_id,
        event_type=PIPELINE_PROPOSED,
        content=f"[Pipeline proposed ({verb}): {title}]",
        db=db,
        metadata=metadata,
    )
    out.message_id = msg.id
    out.metadata = metadata
    logger.info("pipelines: proposal %s posted in room %s (%s)", msg.id, room_id, verb)
    return out


__all__ = [
    "PIPELINE_PROPOSED", "PROPOSAL_PENDING", "PROPOSAL_SAVED", "PROPOSAL_DISMISSED",
    "MAX_PROPOSAL_SPEC_BYTES", "ProposalResult", "room_agents", "resolve_agent",
    "find_pipeline", "node_conditions", "propose",
]
