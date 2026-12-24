"""``propose_task``: where an agent may propose a separate task.

internal design notes, owner's decision R1. Only an
open, unbound dialogue with an agent gets the tool:

* ``direct`` — a direct room whose agent runs on the Hub's model. There is no
  ChatMaster; the room's only agent reviews the approved task (R4).
* ``group`` — a direct dialogue with an agent in a group room that is not bound
  to a task. The room's ChatMaster reviews; the task may go to another agent.

Everything else — a task-bound dialogue, an executor or ChatMaster session, a
direct room whose agent runs on a connector — gets nothing.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Literal, Optional

logger = logging.getLogger(__name__)

ProposalMode = Literal["direct", "group"]


def _value(raw: Any) -> str:
    return str(getattr(raw, "value", raw) or "")


def propose_task_mode(session: Any, room: Any, agent: Any) -> Optional[ProposalMode]:
    """The mode ``propose_task`` runs in for *session*, or ``None`` when it is not offered."""
    if session is None or room is None or agent is None:
        return None
    if getattr(session, "kind", None) != "user_agent_p2":
        return None
    # A p2 dialogue keeps task_id when the router degraded it from p1: that
    # conversation is about an existing task, not a free one.
    if getattr(session, "task_id", None) is not None:
        return None
    room_type = _value(getattr(room, "room_type", None))
    if room_type == "direct":
        from app.core.connector_direct import is_direct_connector

        return None if is_direct_connector(room, agent) else "direct"
    if room_type == "group":
        return "group"
    return None


# ---------------------------------------------------------------------------
# The tool (E1): schema, description and the in-turn handler
# ---------------------------------------------------------------------------

TOOL_NAME = "propose_task"

_DESCRIPTION = (
    "Propose a SEPARATE task for work you found that is not needed to finish what "
    "this dialogue is doing: a serious bug elsewhere, a refactoring, a follow-up "
    "feature. Fill in a self-contained spec: the executor will not see this "
    "dialogue except through it. Do NOT use it for a bug in the unfinished work of "
    "this dialogue (fix it here) or for a small change of a couple of edits (just "
    "do it here). The task starts from the room's working branch (dev) and does "
    "not see the uncommitted or unmerged changes of this dialogue. This tool "
    "creates nothing: it saves a draft and shows the user a card with Approve / "
    "Revise / Reject; the task is created only when the user approves it. You do "
    "not need to ask the user to type 'ok' and must not promise the task already "
    "exists. After the call, continue your reply as usual. To revise a pending "
    "proposal after the user asked for changes, call this tool again with "
    "replaces_proposal_id."
)

_ASSIGNEE_DESCRIPTION = (
    "Nickname of the room agent who should do the task ('@' optional). Leave empty "
    "to do it yourself. The room's ChatMaster cannot be the assignee."
)


def _schema(mode: ProposalMode) -> dict[str, Any]:
    from app.schemas.task_proposal import (
        CONTEXT_MAX,
        CRITERIA_MAX,
        PROBLEM_MAX,
        TITLE_MAX,
    )

    properties: dict[str, Any] = {
        "title": {
            "type": "string",
            "maxLength": TITLE_MAX,
            "description": "Short imperative title of the separate task.",
        },
        "problem": {
            "type": "string",
            "maxLength": PROBLEM_MAX,
            "description": "What is wrong or needed, and why it is not done in this dialogue.",
        },
        "context": {
            "type": "string",
            "maxLength": CONTEXT_MAX,
            "description": "Where in the code, how to reproduce, what was found here.",
        },
        "acceptance_criteria": {
            "type": "array",
            "minItems": 1,
            "maxItems": CRITERIA_MAX,
            "items": {"type": "string"},
            "description": "Checkable criteria the finished task must meet.",
        },
        "replaces_proposal_id": {
            "type": "string",
            "description": "Set only to revise a pending proposal: its proposal_id.",
        },
    }
    if mode == "group":
        properties["assignee"] = {"type": "string", "description": _ASSIGNEE_DESCRIPTION}
    return {
        "type": "object",
        "properties": properties,
        "required": ["title", "problem", "acceptance_criteria"],
    }


def propose_task_tool(mode: ProposalMode, wire: Literal["anthropic", "openai"]) -> dict[str, Any]:
    """The ``propose_task`` schema for *mode* on *wire*.

    A direct room has a single agent, so the schema there has no ``assignee``:
    a weak model is not tempted to name somebody who does not exist.
    """
    schema = _schema(mode)
    if wire == "anthropic":
        return {"name": TOOL_NAME, "description": _DESCRIPTION, "input_schema": schema}
    return {
        "type": "function",
        "function": {"name": TOOL_NAME, "description": _DESCRIPTION, "parameters": schema},
    }


_PROMPT_HINT = (
    "[Separate work]\n"
    "If you find work that is not needed to finish this dialogue (a serious bug "
    "elsewhere, a refactoring, a follow-up feature), do not fix it here: call "
    "propose_task with a self-contained spec, then go on with this dialogue. "
    "The task exists only after the user approves the card; never say it was "
    "created or will appear by itself."
)

_PROMPT_HINT_GROUP = (
    " You may assign it to another agent of the room; the room's ChatMaster "
    "reviews it."
)


def prompt_hint(mode: Optional[ProposalMode]) -> str:
    """The system-prompt lines about ``propose_task`` for *mode* (E4); empty without the tool."""
    if mode == "direct":
        return _PROMPT_HINT
    if mode == "group":
        return _PROMPT_HINT + _PROMPT_HINT_GROUP
    return ""


class ProposalRejected(ValueError):
    """A ``propose_task`` call that cannot become a draft; the text goes to the model."""


def compact_error(exc: Exception) -> str:
    """A short repair instruction for the model, like ``_compact_task_change_error``."""
    message = str(exc).strip() or "the proposal does not match the propose_task contract"
    try:
        from pydantic import ValidationError

        if isinstance(exc, ValidationError) and exc.errors():
            error = exc.errors()[0]
            location = ".".join(str(part) for part in error.get("loc", ())) or "proposal"
            message = f"{location}: {error.get('msg', message)}"
    except Exception:  # noqa: BLE001 — a formatting problem never hides the error
        pass
    message = " ".join(message.split())
    if len(message) > 360:
        message = message[:357].rstrip() + "..."
    return (
        f"Error: propose_task was rejected: {message}. Fix it and call propose_task "
        "again, or continue without it. No draft was saved."
    )


def _nickname_key(value: str) -> str:
    return value.strip().lstrip("@").strip().casefold()


async def _room_agents(room_id: Any, db: Any) -> list[tuple[Any, str]]:
    """``(agent_id, nickname)`` of every agent linked to the room."""
    from sqlalchemy import select

    from app.models.agent import Agent
    from app.models.room import RoomAgentLink

    rows = (
        await db.execute(
            select(Agent.id, Agent.nickname)
            .join(RoomAgentLink, RoomAgentLink.agent_id == Agent.id)
            .where(RoomAgentLink.room_id == room_id)
        )
    ).all()
    return [(row[0], row[1] or "") for row in rows]


def resolve_assignee(
    mode: ProposalMode,
    nickname: Optional[str],
    *,
    proposing_agent_id: Any,
    room_agents: list[tuple[Any, str]],
    chat_master_id: Any,
) -> Any:
    """The agent id the proposal is assigned to, or :class:`ProposalRejected`.

    R2: in a direct room the executor is always the proposing agent. In a group
    room a nickname names a room agent; empty means the proposing agent; the
    ChatMaster never executes tasks (O3).
    """
    if mode == "direct" or not nickname:
        return proposing_agent_id
    key = _nickname_key(nickname)
    match = next((agent_id for agent_id, nick in room_agents if nick and _nickname_key(nick) == key), None)
    if match is None:
        known = ", ".join(
            f"@{nick}" for agent_id, nick in room_agents if nick and agent_id != chat_master_id
        )
        raise ProposalRejected(
            f"assignee @{nickname} is not an agent of this room"
            + (f"; room agents: {known}" if known else "")
            + "; leave assignee empty to do it yourself"
        )
    if chat_master_id is not None and match == chat_master_id:
        raise ProposalRejected(
            f"@{nickname} is the room's ChatMaster, which does not execute tasks; "
            "name another room agent or leave assignee empty"
        )
    return match


def load_drafts(snapshot: Optional[dict[str, Any]]) -> list[Any]:
    """The stored revisions of a dialogue; an unreadable entry is skipped, not fatal."""
    from app.schemas.task_proposal import SNAPSHOT_KEY, TaskProposalDraft

    drafts = []
    for raw in (snapshot or {}).get(SNAPSHOT_KEY) or []:
        try:
            drafts.append(TaskProposalDraft.model_validate(raw))
        except Exception:  # noqa: BLE001
            logger.warning("task_proposal: skipping an unreadable stored draft: %r", raw)
    return drafts


def add_draft(
    drafts: list[Any],
    spec: Any,
    *,
    proposing_agent_id: Any,
    assignee_agent_id: Any,
) -> tuple[list[Any], Any, Any]:
    """Apply limits and add *spec* as a new pending draft.

    Returns ``(drafts, new_draft, superseded_draft_or_None)``; raises
    :class:`ProposalRejected` when the limits (O2) refuse it.
    """
    from app.schemas.task_proposal import TaskProposalDraft, limit_error

    reason = limit_error(drafts, spec)
    if reason is not None:
        raise ProposalRejected(reason)
    replaced = None
    if spec.replaces_proposal_id is not None:
        replaced = next(d for d in drafts if d.proposal_id == spec.replaces_proposal_id)
    draft = TaskProposalDraft(
        revision=(replaced.revision + 1) if replaced is not None else 1,
        spec=spec,
        proposed_by_agent_id=proposing_agent_id,
        assignee_agent_id=assignee_agent_id,
    )
    if replaced is not None:
        replaced.status = "superseded"
        replaced.superseded_by = draft.proposal_id
        replaced.decided_at = draft.created_at
    return [*drafts, draft], draft, replaced


def card_metadata(
    session_id: Any,
    draft: Any,
    *,
    mode: ProposalMode,
    assignee_nickname: str,
    replaced: Any = None,
) -> dict[str, Any]:
    """A self-contained payload the chat card is drawn from (like ``pending_task_change``)."""
    spec = draft.spec.model_dump(mode="json", exclude={"replaces_proposal_id", "assignee"})
    return {
        "kind": "task_proposal",
        "session_id": str(session_id),
        "proposal_id": str(draft.proposal_id),
        "revision": draft.revision,
        "status": draft.status,
        "mode": mode,
        "spec": spec,
        "proposed_by_agent_id": str(draft.proposed_by_agent_id),
        "assignee_agent_id": str(draft.assignee_agent_id),
        "assignee_nickname": assignee_nickname,
        "replaces_proposal_id": str(replaced.proposal_id) if replaced is not None else None,
        "created_at": draft.created_at.isoformat(),
    }


def _success_text(draft: Any, assignee_nickname: str, self_assigned: bool) -> str:
    who = "you" if self_assigned else f"@{assignee_nickname}"
    revised = f" (revision {draft.revision})" if draft.revision > 1 else ""
    return (
        f"Proposal {draft.proposal_id}{revised} is saved and shown to the user as a card; "
        f"assignee: {who}. Nothing is created until the user approves it. Continue "
        "your reply: briefly say what you proposed and carry on with this dialogue's "
        "work. Do not ask the user to type 'ok'."
    )


async def handle_propose_task(
    *,
    session_id: Any,
    agent_id: Any,
    tool_input: Any,
    db: Any,
) -> tuple[str, bool]:
    """Run one ``propose_task`` call inside a dialogue turn.

    Returns ``(text for the model, is_error)``. Never raises for a bad call:
    the model gets a repair instruction and no draft is saved. On success the
    draft is stored in ``session.context_snapshot`` and the card message is
    emitted (which commits).
    """
    from app.core.room_coordinator import get_cm_agent_id
    from app.models.agent import Agent
    from app.models.room import Room
    from app.models.session.base import Session
    from app.schemas.task_proposal import SNAPSHOT_KEY, TaskProposalSpec

    try:
        spec = TaskProposalSpec.model_validate(tool_input if isinstance(tool_input, dict) else {})
    except Exception as exc:  # noqa: BLE001
        return compact_error(exc), True

    session = await db.get(Session, session_id)
    room = await db.get(Room, session.room_id) if session is not None else None
    agent = await db.get(Agent, agent_id) if agent_id is not None else None
    mode = propose_task_mode(session, room, agent)
    if mode is None:
        return compact_error(ProposalRejected("propose_task is not available in this dialogue")), True

    try:
        room_agents = await _room_agents(room.id, db) if mode == "group" else []
        assignee_id = resolve_assignee(
            mode,
            spec.assignee,
            proposing_agent_id=agent.id,
            room_agents=room_agents,
            chat_master_id=get_cm_agent_id(room) if mode == "group" else None,
        )
        drafts, draft, replaced = add_draft(
            load_drafts(session.context_snapshot),
            spec,
            proposing_agent_id=agent.id,
            assignee_agent_id=assignee_id,
        )
    except ProposalRejected as exc:
        return compact_error(exc), True

    if assignee_id == agent.id:
        assignee_nickname = agent.nickname or ""
    else:
        assignee_nickname = next((nick for aid, nick in room_agents if aid == assignee_id), "")

    snap = dict(session.context_snapshot or {})
    snap[SNAPSHOT_KEY] = [d.model_dump(mode="json") for d in drafts]
    session.context_snapshot = snap
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(session, "context_snapshot")
    except (AttributeError, KeyError):
        pass
    db.add(session)
    await db.flush()

    from app.core.events import emit_event
    from app.models.message import TASK_PROPOSED

    await emit_event(
        room_id=room.id,
        event_type=TASK_PROPOSED,
        content=f"[Task proposed: {spec.title}]",
        db=db,
        sender_agent_id=agent.id,
        metadata=card_metadata(
            session.id, draft, mode=mode, assignee_nickname=assignee_nickname, replaced=replaced
        ),
    )
    logger.info(
        "task_proposal: session %s agent %s proposed %s (revision %d, mode %s, assignee %s)",
        session.id, agent.id, draft.proposal_id, draft.revision, mode, assignee_id,
    )
    return _success_text(draft, assignee_nickname, assignee_id == agent.id), False


# ---------------------------------------------------------------------------
# The card's actions (E2): approve, reject, revise
# ---------------------------------------------------------------------------

REVISION_TEXT_MAX = 4_000


class ProposalActionError(Exception):
    """A card action that cannot proceed; the endpoint turns it into an HTTP error."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)

    def detail(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


def find_draft(drafts: list[Any], proposal_id: Any) -> Any:
    """The stored revision with *proposal_id*, or :class:`ProposalActionError` 404."""
    wanted = str(proposal_id)
    draft = next((d for d in drafts if str(d.proposal_id) == wanted), None)
    if draft is None:
        raise ProposalActionError(404, "proposal_not_found", "No such task proposal in this dialogue")
    return draft


def store_drafts(session: Any, drafts: list[Any]) -> None:
    from app.schemas.task_proposal import SNAPSHOT_KEY

    snap = dict(session.context_snapshot or {})
    snap[SNAPSHOT_KEY] = [d.model_dump(mode="json") for d in drafts]
    session.context_snapshot = snap
    try:
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(session, "context_snapshot")
    except (AttributeError, KeyError):
        pass


def _not_pending(draft: Any) -> ProposalActionError:
    return ProposalActionError(
        409, f"proposal_{draft.status}", f"This proposal is already {draft.status}"
    )


def _approved_result(draft: Any, *, idempotent: bool, dispatch: str) -> dict[str, Any]:
    return {
        "status": "approved",
        "proposal_id": str(draft.proposal_id),
        "task_id": str(draft.task_id) if draft.task_id else None,
        "dispatch": dispatch,
        "dispatch_error": draft.dispatch_error,
        "idempotent": idempotent,
    }


async def _emit_decided(session: Any, draft: Any, db: Any, **extra: Any) -> None:
    from app.core.events import emit_event
    from app.models.message import TASK_PROPOSAL_DECIDED

    await emit_event(
        room_id=session.room_id,
        event_type=TASK_PROPOSAL_DECIDED,
        content=f"[Task proposal {draft.status}: {draft.spec.title}]",
        db=db,
        task_id=draft.task_id,
        metadata={
            "kind": "task_proposal_decision",
            "session_id": str(session.id),
            "proposal_id": str(draft.proposal_id),
            "status": draft.status,
            "task_id": str(draft.task_id) if draft.task_id else None,
            "dispatch_error": draft.dispatch_error,
            **extra,
        },
    )


async def _existing_task(session: Any, title: str, db: Any) -> Any:
    """A task this dialogue already created for *title* — the double-approve safety net.

    A turn that was running while the user clicked may write back its own copy
    of the snapshot and hide the approval; titles are unique per dialogue
    (``limit_error``), so the board itself answers "was it created already".
    """
    from sqlalchemy import select

    from app.models.task import TASK_ORIGIN_AGENT_PROPOSED, Task

    return (
        await db.execute(
            select(Task)
            .where(
                Task.origin == TASK_ORIGIN_AGENT_PROPOSED,
                Task.origin_session_id == session.id,
                Task.title == title,
            )
            .limit(1)
        )
    ).scalars().first()


async def _archive_llm_config(room: Any, task: Any, db: Any) -> Optional[dict[str, Any]]:
    """The digest model: the task's effective coordinator (R4), as for the plan archive."""
    from app.core.room_coordinator import direct_room_task_coordinator, resolve_planner_llm_config
    from app.models.agent import Agent

    try:
        direct = await direct_room_task_coordinator(room, task, db)
        if direct is not None:
            agent = await db.get(Agent, direct)
            raw = getattr(agent, "llm_config", None)
            return dict(raw) if isinstance(raw, dict) and raw else None
        _agent, config = await resolve_planner_llm_config(room, db)
        return config or None
    except Exception:  # noqa: BLE001 — no digest is better than no archive
        return None


async def approve_proposal(session: Any, proposal_id: Any, db: Any) -> dict[str, Any]:
    """Create the task an approved card describes, archive the dialogue, start it.

    Works on a closed dialogue too: everything comes from the stored draft.
    A repeated click returns the task already created. A dispatch refusal
    does not undo the task: the result (and the card) say it was created but
    not started, with the refusal code.
    """
    from app.core.session_close import resource_lock
    from app.core.task_deps import create_tasks_with_deps
    from app.models.room import Room
    from app.models.task import TASK_ORIGIN_AGENT_PROPOSED, DispatchStatus, Task, TaskState
    from app.schemas.task_proposal import render_task_description

    drafts = load_drafts(session.context_snapshot)
    draft = find_draft(drafts, proposal_id)
    if draft.status == "approved" and draft.task_id is not None:
        return _approved_result(draft, idempotent=True, dispatch="unchanged")
    if draft.status != "pending":
        raise _not_pending(draft)

    room = await db.get(Room, session.room_id)
    if room is None:
        raise ProposalActionError(404, "room_not_found", "The room no longer exists")
    room_agent_ids = {agent_id for agent_id, _nick in await _room_agents(room.id, db)}
    if draft.assignee_agent_id not in room_agent_ids:
        raise ProposalActionError(
            409, "assignee_not_in_room",
            "The proposed assignee is no longer in this room; reject the proposal or ask for a revision",
        )

    await resource_lock(db, room.id)
    now = datetime.now(timezone.utc)
    task = await _existing_task(session, draft.spec.title, db)
    created_now = task is None
    if created_now:
        task = Task(
            room_id=room.id,
            goal_id=None,
            title=draft.spec.title,
            description=render_task_description(draft.spec),
            assigned_agent_id=draft.assignee_agent_id,
            created_by_agent_id=draft.proposed_by_agent_id,
            state=TaskState.ASSIGNED,
            origin=TASK_ORIGIN_AGENT_PROPOSED,
            origin_session_id=session.id,
        )
        db.add(task)
        task = (await create_tasks_with_deps([(None, [], task)], db))[0]

    draft.status = "approved"
    draft.task_id = task.id
    draft.decided_at = now
    store_drafts(session, drafts)
    db.add(session)
    await db.flush()

    if created_now:
        from app.core.events import emit_event

        await emit_event(
            room_id=room.id,
            event_type="TASK_CREATED",
            content=f"Task '{task.title}' created",
            db=db,
            task_id=task.id,
            metadata={
                "task_id": str(task.id),
                "task_title": task.title,
                "goal_id": None,
                "assigned_agent_id": str(task.assigned_agent_id),
                "session_id": str(session.id),
                "origin": TASK_ORIGIN_AGENT_PROPOSED,
                "proposal_id": str(draft.proposal_id),
            },
        )
    # The approval is durable before the slow part (digest, dispatch); this
    # also ends the room lock and the dialogue row lock.
    await db.commit()

    if created_now:
        # Written BEFORE dispatch: the executor's prompt links the archive only
        # if the file exists when it starts.
        try:
            from app.core import plan_dialogue

            await plan_dialogue.archive_for_task(
                room.id,
                task.id,
                session,
                db,
                goal_id=None,
                task_title=task.title or "",
                llm_config=await _archive_llm_config(room, task, db),
                approved_spec=task.description or "",
            )
        except Exception as exc:  # noqa: BLE001 — the task stands without an archive
            logger.warning("task_proposal: dialogue archive failed for task %s: %s", task.id, exc)

    dispatch = "not_scheduled"
    if task.assigned_agent_id is not None and task.dispatch_status == DispatchStatus.READY:
        from app.core.proxy_session import TaskDispatchPreflightError, request_task_dispatch

        try:
            outcome = await request_task_dispatch(task, room.id, db, source="propose_task_approve")
        except TaskDispatchPreflightError as exc:
            draft.dispatch_error = exc.code
            logger.info("task_proposal: task %s created, not started: %s", task.id, exc.code)
        else:
            dispatch = "scheduled" if outcome == "started" else outcome

    if draft.dispatch_error is not None:
        # Re-read: the dialogue may have moved on while the archive was written.
        await db.refresh(session)
        fresh = load_drafts(session.context_snapshot)
        for stored in fresh:
            if stored.proposal_id == draft.proposal_id:
                stored.status, stored.task_id = "approved", task.id
                stored.decided_at = stored.decided_at or now
                stored.dispatch_error = draft.dispatch_error
        store_drafts(session, fresh)
        db.add(session)
    await _emit_decided(session, draft, db, dispatch=dispatch)
    await db.commit()
    logger.info(
        "task_proposal: %s approved in session %s -> task %s (created=%s, dispatch=%s, error=%s)",
        draft.proposal_id, session.id, task.id, created_now, dispatch, draft.dispatch_error,
    )
    return _approved_result(draft, idempotent=not created_now, dispatch=dispatch)


async def reject_proposal(session: Any, proposal_id: Any, db: Any) -> dict[str, Any]:
    """Mark a pending proposal rejected; nothing else changes. Repeating it is harmless."""
    drafts = load_drafts(session.context_snapshot)
    draft = find_draft(drafts, proposal_id)
    if draft.status == "rejected":
        return {"status": "rejected", "proposal_id": str(draft.proposal_id), "idempotent": True}
    if draft.status != "pending":
        raise _not_pending(draft)
    draft.status = "rejected"
    draft.decided_at = datetime.now(timezone.utc)
    store_drafts(session, drafts)
    db.add(session)
    await db.flush()
    await _emit_decided(session, draft, db)
    await db.commit()
    return {"status": "rejected", "proposal_id": str(draft.proposal_id), "idempotent": False}


def revision_request(session: Any, proposal_id: Any, text: str) -> tuple[Any, str]:
    """Check that *proposal_id* can be revised; return ``(draft, text for the agent)``.

    The agent answers with a new revision through ``replaces_proposal_id``.
    """
    text = (text or "").strip()
    if not text:
        raise ProposalActionError(422, "empty_revision", "Describe what to change in the proposal")
    if len(text) > REVISION_TEXT_MAX:
        raise ProposalActionError(
            422, "revision_too_long", f"The revision request is longer than {REVISION_TEXT_MAX} characters"
        )
    draft = find_draft(load_drafts(session.context_snapshot), proposal_id)
    if draft.status != "pending":
        raise _not_pending(draft)
    if not session.is_open:
        raise ProposalActionError(
            409, "dialogue_closed",
            "This dialogue is closed, so the agent cannot revise the proposal; approve or reject it",
        )
    model_text = (
        f"[The user asked to revise task proposal {draft.proposal_id}]: {text}\n"
        f"[Call propose_task with replaces_proposal_id={draft.proposal_id} and the revised spec.]"
    )
    return draft, model_text
