"""Hub decisions for room MCP access modes (internal design notes E3).

``core.mcp_access`` holds the pure rules; this module does the I/O around
them for one MCP call:

* :func:`room_access_mode` — the server's mode in the room (no row = ``ask``);
* :func:`confirm_risky_call` — the ``confirm`` gate before a risky tool (R3):
  an Allow / Allow All / Deny card, the same shape as the VPS policy card;
  "Allow All" switches *this server in this room* to ``trusted`` (R7);
* :class:`ElicitationHandler` — answers a server's ``elicitation/create``
  relayed by the Gateway's streamed ``/v1/execute``: auto-accept in
  ``trusted`` (R5), covered by the pre-call approval in ``confirm`` when the
  question is a pure yes/no, otherwise an ``MCP_ELICITATION`` form card;
* ``MCP_ACCESS_DECISION`` room events — the audit of every decision.

In a proxy session (an agent running a task) ChatMaster decides first (R6,
E4, ``core.mcp_access_cm``); ``ask_user`` or a ChatMaster failure falls back
to the person's card.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import mcp_access
from app.core.events import emit_event
from app.core.mcp_access import McpAccessMode

logger = logging.getLogger(__name__)

#: How long the confirm card waits before the call is refused as unanswered.
CONFIRM_TIMEOUT_SECONDS = int(os.getenv("MCP_ACCESS_CONFIRM_TIMEOUT_SECONDS", "300"))
#: How long an elicitation card waits. Kept below the Gateway's
#: ``MCP_ELICITATION_TIMEOUT_SECONDS`` (300): otherwise the Gateway answers
#: ``cancel`` while the card is still open and the person's answer is lost.
ELICITATION_TIMEOUT_SECONDS = int(os.getenv("MCP_ELICITATION_HUB_TIMEOUT_SECONDS", "270"))

#: The server's own reply appended to a declined/unanswered call, for the agent.
_SERVER_REPLY_CHARS = 2000

DECIDED_BY_USER = "user"
DECIDED_BY_AUTO = "auto"  # trusted mode, R5
DECIDED_BY_PRE_CALL = "pre_call_approval"  # confirm mode, covered yes/no question
DECIDED_BY_TIMEOUT = "timeout"
DECIDED_BY_HUB = "hub"  # a form the Hub cannot show
DECIDED_BY_GATEWAY = "gateway"  # the Gateway answered itself (bad form / its timeout)
DECIDED_BY_CM = "chat_master"  # proxy session, R6

#: The shortest card wait left after ChatMaster passed a question on.
_MIN_CARD_SECONDS = 30

CONFIRM_ALLOW = "Allow"
CONFIRM_ALLOW_ALL = "Allow All"
CONFIRM_DENY = "Deny"
ELICITATION_ACCEPT = "Accept"
ELICITATION_DECLINE = "Decline"


async def room_access_mode(db: Any, room_id: UUID, installed_item_id: UUID) -> McpAccessMode:
    """The server's mode in the room; a missing row or any failure reads ``ask``."""
    if db is None:
        return mcp_access.DEFAULT_MODE
    from app.models.market import RoomMcpAccess

    try:
        value = await db.scalar(
            select(RoomMcpAccess.mode).where(
                RoomMcpAccess.room_id == room_id,
                RoomMcpAccess.user_installed_item_id == installed_item_id,
            )
        )
    except Exception:
        logger.warning(
            "mcp_access: failed to read access mode (room=%s item=%s)", room_id, installed_item_id, exc_info=True,
        )
        return mcp_access.DEFAULT_MODE
    return mcp_access.parse_mode(value) if isinstance(value, str) else mcp_access.DEFAULT_MODE


async def server_display_name(db: Any, installed_item_id: UUID) -> str:
    from app.core.mcp_gateway import _safe_mcp_display_name
    from app.models.market import UserInstalledItem

    try:
        item = await db.get(UserInstalledItem, installed_item_id)
    except Exception:
        item = None
    return _safe_mcp_display_name(item) if isinstance(item, UserInstalledItem) else "MCP server"


async def audit_decision(
    db: Any,
    *,
    room_id: UUID,
    installed_item_id: UUID,
    server: str,
    tool: str,
    mode: McpAccessMode,
    stage: str,
    decided_by: str,
    action: str,
    message: str | None = None,
    answer: Any = None,
    user_id: str | None = None,
    reason: str | None = None,
    agent_id: UUID | None = None,
    question_id: str | None = None,
) -> None:
    """``MCP_ACCESS_DECISION`` in the room history: who decided what, for which call.

    Never the call's arguments (they may carry anything); the server's question
    and the answered fields, with long strings cut.
    """
    who = {
        DECIDED_BY_USER: "the user",
        DECIDED_BY_AUTO: f"automatically (mode {mode.value})",
        DECIDED_BY_PRE_CALL: "by the approval given before the call",
        DECIDED_BY_TIMEOUT: "nobody in time",
        DECIDED_BY_HUB: "the Hub (the form cannot be shown)",
        DECIDED_BY_GATEWAY: "the MCP Gateway",
        DECIDED_BY_CM: "ChatMaster",
    }.get(decided_by, decided_by)
    what = "call" if stage == "pre_call" else "question"
    content = f"MCP {server}: '{tool}' {what} — {action} ({who})"
    if message:
        content += f": {message[:300]}"
    if reason:
        content += f"\nReason: {reason[: mcp_access.AUDIT_STRING_CHARS]}"
    metadata: dict[str, Any] = {
        "installed_item_id": str(installed_item_id),
        "server": server,
        "tool": tool,
        "mode": mode.value,
        "stage": stage,
        "decided_by": decided_by,
        "action": action,
    }
    if message:
        metadata["message"] = message[: mcp_access.MAX_MESSAGE_CHARS]
    if answer:
        metadata["answer"] = mcp_access.summarize_answer(answer)
    if user_id:
        metadata["user_id"] = user_id
    if reason:
        metadata["reason"] = reason[: mcp_access.AUDIT_STRING_CHARS]
    if agent_id:
        metadata["agent_id"] = str(agent_id)
    if question_id:
        # The card this decision closes: the UI shows the card's outcome from it.
        metadata["question_id"] = question_id
    try:
        await emit_event(
            room_id=room_id,
            event_type="MCP_ACCESS_DECISION",
            content=content,
            db=db,
            metadata=metadata,
            sender_type="system",
        )
    except Exception:
        logger.warning(
            "mcp_access: failed to record decision (room=%s tool=%s)", room_id, tool, exc_info=True,
        )


async def switch_server_to_trusted(
    db: Any,
    *,
    room_id: UUID,
    installed_item_id: UUID,
    server: str,
    user_id: str | None = None,
) -> bool:
    """R7 — "Allow All": this server in this room becomes ``trusted``.

    Same row and same ``ROOM_MCP_ACCESS_CHANGED`` event as the panel switch
    (``PUT /rooms/{id}/mcp-servers/{item}/access``), with
    ``decided_by: "approval_card"``. Returns False when the row could not be
    written; the caller then still runs the one call the person approved.
    """
    from datetime import datetime, timezone

    from app.models.market import RoomMcpAccess

    try:
        access = await db.get(RoomMcpAccess, (room_id, installed_item_id))
        previous = mcp_access.parse_mode(access.mode).value if isinstance(access, RoomMcpAccess) else "ask"
        if previous == McpAccessMode.trusted.value:
            return True
        if not isinstance(access, RoomMcpAccess):
            access = RoomMcpAccess(room_id=room_id, user_installed_item_id=installed_item_id)
            db.add(access)
        access.mode = McpAccessMode.trusted.value
        access.updated_by = UUID(user_id) if user_id else None
        access.updated_at = datetime.now(timezone.utc)
        await db.commit()
    except Exception:
        logger.exception(
            "mcp_access: failed to switch server to trusted (room=%s item=%s)", room_id, installed_item_id,
        )
        try:
            await db.rollback()
        except Exception:
            pass
        return False

    metadata: dict[str, Any] = {
        "installed_item_id": str(installed_item_id),
        "mode": McpAccessMode.trusted.value,
        "previous_mode": previous,
        "decided_by": "approval_card",
    }
    if user_id:
        metadata["user_id"] = user_id
    try:
        await emit_event(
            room_id=room_id,
            event_type="ROOM_MCP_ACCESS_CHANGED",
            content=(
                f"MCP {server}: access mode {previous.capitalize()} → Trusted ('Allow All' on the "
                "approval card). Its tools run without confirmation and its questions are answered "
                "automatically; every decision stays in the Room history."
            ),
            db=db,
            metadata=metadata,
            sender_type="system",
        )
    except Exception:
        logger.warning("mcp_access: failed to record trusted switch (room=%s)", room_id, exc_info=True)
    return True


async def _wait_answer(
    db: Any,
    *,
    room_id: UUID,
    session_id: UUID,
    event_type: str,
    content: str,
    metadata: dict[str, Any],
    timeout_seconds: int,
    question_id: str | None = None,
) -> dict[str, Any] | None:
    """Emit a card and wait for its answer via ``ask_user_registry``; None = no answer.

    ``question_id`` lets the caller put the same id in the audit event that
    closes the card.
    """
    from app.core import ask_user_registry as _reg

    question_id = question_id or str(uuid4())
    data = {**metadata, "question_id": question_id, "session_id": str(session_id), "timeout_seconds": timeout_seconds}
    try:
        await emit_event(room_id=room_id, event_type=event_type, content=content, db=db, metadata=data)
    except Exception:
        logger.exception("mcp_access: failed to emit %s card (room=%s)", event_type, room_id)
        return None
    pq = _reg.register(question_id, session_id, room_id, data)
    try:
        await asyncio.wait_for(pq.event.wait(), timeout=float(timeout_seconds))
    except asyncio.TimeoutError:
        return None
    finally:
        _reg.expire(question_id)
    return pq.answer or {}


async def confirm_risky_call(
    db: Any,
    *,
    room_id: UUID,
    session_id: UUID,
    installed_item_id: UUID,
    server: str,
    tool: str,
    question_id: str | None = None,
) -> tuple[str, str | None]:
    """The ``confirm`` gate (R3): ``("allow" | "allow_all" | "deny" | "timeout", user_id)``."""
    question_text = (
        f"The agent wants to call '{tool}' on MCP server '{server}'.\n"
        "The server does not mark this tool as read-only, and the server's access mode in this "
        "Room is Confirm."
    )
    questions = [
        {
            "question": question_text,
            "header": "MCP access",
            "options": [
                {
                    "label": CONFIRM_ALLOW,
                    "description": "Run exactly this call now. The next risky call of this server asks again.",
                },
                {
                    "label": CONFIRM_ALLOW_ALL,
                    "description": (
                        "Run and stop asking: this server's access mode in this Room becomes Trusted. "
                        "Its tools run without confirmation and its own questions are answered "
                        "automatically; every call stays in the Room history."
                    ),
                },
                {
                    "label": CONFIRM_DENY,
                    "description": "Do not run. The agent is told the call was declined; nothing is charged.",
                },
            ],
        }
    ]
    answer = await _wait_answer(
        db,
        room_id=room_id,
        session_id=session_id,
        event_type="AGENT_QUESTION",
        content=question_text,
        metadata={
            "questions": questions,
            "mcp_access": {"installed_item_id": str(installed_item_id), "server": server, "tool": tool},
        },
        timeout_seconds=CONFIRM_TIMEOUT_SECONDS,
        question_id=question_id,
    )
    if answer is None:
        return "timeout", None
    user_id = answer.get("user_id") if isinstance(answer.get("user_id"), str) else None
    selected = answer.get("selected_options") or []
    if CONFIRM_ALLOW_ALL in selected:
        return "allow_all", user_id
    if CONFIRM_ALLOW in selected:
        return "allow", user_id
    return "deny", user_id


class ElicitationHandler:
    """Answers the questions one MCP call's server asks (Gateway NDJSON frames).

    Remembers what happened so :meth:`agent_text` can tell the agent why the
    call did not do what it asked for.
    """

    def __init__(
        self,
        db: Any,
        *,
        room_id: UUID,
        session_id: UUID,
        installed_item_id: UUID,
        server: str | None,
        tool: str,
        mode: McpAccessMode,
        preapproved: bool = False,
        arguments: Any = None,
    ) -> None:
        self.db = db
        self.room_id = room_id
        self.session_id = session_id
        self.installed_item_id = installed_item_id
        #: Resolved on the first question: most calls never ask one.
        self.server = server
        self.tool = tool
        self.mode = mode
        self.preapproved = preapproved
        #: Shown to ChatMaster (R6), never written to the audit.
        self.arguments = arguments
        self.declined_by: str | None = None
        self.decline_reason: str | None = None
        self.unanswered = False
        self.bad_question = False

    async def _server_name(self) -> str:
        if self.server is None:
            self.server = await server_display_name(self.db, self.installed_item_id)
        return self.server

    async def _audit(self, decided_by: str, action: str, message: str | None, answer: Any = None,
                     user_id: str | None = None, reason: str | None = None,
                     agent_id: UUID | None = None, question_id: str | None = None) -> None:
        await self._server_name()
        await audit_decision(
            self.db,
            room_id=self.room_id,
            installed_item_id=self.installed_item_id,
            server=self.server,
            tool=self.tool,
            mode=self.mode,
            stage="elicitation",
            decided_by=decided_by,
            action=action,
            message=message,
            answer=answer,
            user_id=user_id,
            reason=reason,
            agent_id=agent_id,
            question_id=question_id,
        )

    async def ask(self, message: Any, schema: Any) -> dict[str, Any]:
        """One ``elicitation`` frame → the ``{"action", "content"?}`` to send back."""
        message = message if isinstance(message, str) else ""
        await self._server_name()
        if schema is None:
            schema = {"type": "object", "properties": {}}
        try:
            mcp_access.validate_requested_schema(schema)
        except mcp_access.ElicitationSchemaError:
            self.bad_question = True
            await self._audit(DECIDED_BY_HUB, "decline", message)
            return {"action": "decline"}

        if self.mode is McpAccessMode.trusted:
            content = mcp_access.auto_accept_content(schema)
            if content is not None:
                await self._audit(DECIDED_BY_AUTO, "accept", message, content)
                return {"action": "accept", "content": content}
        elif (
            self.mode is McpAccessMode.confirm
            and self.preapproved
            and mcp_access.is_pure_confirmation(schema)
        ):
            content = mcp_access.auto_accept_content(schema)
            if content is not None:
                await self._audit(DECIDED_BY_PRE_CALL, "accept", message, content)
                return {"action": "accept", "content": content}

        # R6 belongs to Confirm only: in Ask every question is the person's,
        # in Trusted a value the Hub cannot choose is the person's (R5).
        started = time.monotonic()
        if self.mode is McpAccessMode.confirm:
            decided = await self._ask_chat_master(message, schema)
            if decided is not None:
                return decided
        waited = int(time.monotonic() - started)
        return await self._ask_person(
            message, schema, timeout_seconds=max(_MIN_CARD_SECONDS, ELICITATION_TIMEOUT_SECONDS - waited),
        )

    async def _ask_chat_master(self, message: str, schema: dict[str, Any]) -> dict[str, Any] | None:
        """R6: in a proxy session ChatMaster answers first; None = ask the person."""
        from app.core import mcp_access_cm

        decision = await mcp_access_cm.decide(
            self.db,
            session_id=self.session_id,
            server=self.server or "MCP server",
            tool=self.tool,
            arguments=self.arguments,
            stage=mcp_access_cm.STAGE_ELICITATION,
            message=message,
            schema=schema,
        )
        if decision is None:
            return None
        if decision.verdict == mcp_access_cm.VERDICT_APPROVE:
            await self._audit(DECIDED_BY_CM, "accept", message, decision.content,
                              reason=decision.reason, agent_id=decision.agent_id)
            return {"action": "accept", "content": decision.content or {}}
        self.declined_by = DECIDED_BY_CM
        self.decline_reason = decision.reason or None
        await self._audit(DECIDED_BY_CM, "decline", message, reason=decision.reason, agent_id=decision.agent_id)
        return {"action": "decline"}

    async def _ask_person(self, message: str, schema: dict[str, Any], *,
                          timeout_seconds: int = ELICITATION_TIMEOUT_SECONDS) -> dict[str, Any]:
        card_text = f"MCP server '{self.server}' asks while running '{self.tool}':\n{message}"
        question_id = str(uuid4())
        answer = await _wait_answer(
            self.db,
            room_id=self.room_id,
            session_id=self.session_id,
            event_type="MCP_ELICITATION",
            content=card_text,
            metadata={
                "installed_item_id": str(self.installed_item_id),
                "server": self.server,
                "tool": self.tool,
                "mode": self.mode.value,
                "message": message,
                "requestedSchema": schema,
                "options": [ELICITATION_ACCEPT, ELICITATION_DECLINE],
            },
            timeout_seconds=timeout_seconds,
            question_id=question_id,
        )
        if answer is None:
            self.unanswered = True
            await self._audit(DECIDED_BY_TIMEOUT, "cancel", message, question_id=question_id)
            return {"action": "cancel"}
        user_id = answer.get("user_id") if isinstance(answer.get("user_id"), str) else None
        if ELICITATION_ACCEPT in (answer.get("selected_options") or []):
            try:
                content = mcp_access.validate_answer_content(schema, answer.get("content"))
            except mcp_access.ElicitationSchemaError:
                # The answer endpoint checks the form first; reaching here means
                # the check was bypassed. Never send the server a bad answer.
                content = None
            if content is not None:
                await self._audit(DECIDED_BY_USER, "accept", message, content, user_id,
                                  question_id=question_id)
                return {"action": "accept", "content": content}
        self.declined_by = DECIDED_BY_USER
        await self._audit(DECIDED_BY_USER, "decline", message, user_id=user_id, question_id=question_id)
        return {"action": "decline"}

    async def gateway_declined(self, frame: dict[str, Any]) -> None:
        """The Gateway answered a question itself (unsupported form / its own timeout)."""
        reason = frame.get("reason")
        if reason == "timeout":
            self.unanswered = True
            action = "cancel"
        else:
            self.bad_question = True
            action = "decline"
        message = frame.get("message") if isinstance(frame.get("message"), str) else None
        await self._audit(DECIDED_BY_GATEWAY, action, message)

    def agent_text(self, server_reply: str) -> str | None:
        """What the agent gets instead of the bare server reply, or None to keep it."""
        server = self.server or "MCP server"
        if self.declined_by:
            who = "ChatMaster" if self.declined_by == DECIDED_BY_CM else "the user"
            head = mcp_access.agent_declined_text(self.tool, server, decided_by=who)
            if self.decline_reason:
                head += f"\nChatMaster's reason: {self.decline_reason}"
        elif self.unanswered:
            head = mcp_access.agent_unanswered_text(self.tool, server)
        elif self.bad_question:
            head = mcp_access.agent_bad_question_text(self.tool, server)
        else:
            return None
        reply = (server_reply or "").strip()
        if reply:
            head += f"\nThe server replied: {reply[:_SERVER_REPLY_CHARS]}"
        return head
