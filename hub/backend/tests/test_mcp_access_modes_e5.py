"""Room MCP access modes — card ↔ decision link for the UI (internal design notes E5).

The UI shows a card's outcome from the ``MCP_ACCESS_DECISION`` event that
closes it, so that event carries the card's ``question_id``. Fully mocked.
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import mcp_access_runtime
from app.core.mcp_access import McpAccessMode
from app.core.mcp_access_runtime import ElicitationHandler

ROOM = uuid.uuid4()
ITEM = uuid.uuid4()
NEEDS_SIZE = {"type": "object", "properties": {"size": {"type": "number"}}, "required": ["size"]}


def _handler() -> ElicitationHandler:
    return ElicitationHandler(
        MagicMock(), room_id=ROOM, session_id=uuid.uuid4(), installed_item_id=ITEM,
        server="trading", tool="open_position", mode=McpAccessMode.ask,
    )


def _audits(emit: AsyncMock) -> list[dict]:
    return [c.kwargs["metadata"] for c in emit.await_args_list if c.kwargs["event_type"] == "MCP_ACCESS_DECISION"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply, action",
    [
        ({"selected_options": ["Accept"], "content": {"size": 1}, "user_id": "u"}, "accept"),
        ({"selected_options": ["Decline"], "user_id": "u"}, "decline"),
        (None, "cancel"),
    ],
)
async def test_elicitation_decision_names_its_card(reply, action):
    with (
        patch("app.core.mcp_access_runtime.emit_event", new_callable=AsyncMock) as emit,
        patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock, return_value=reply) as card,
    ):
        await _handler().ask("Size?", NEEDS_SIZE)
    question_id = card.await_args.kwargs["question_id"]
    assert question_id
    [audit] = _audits(emit)
    assert audit["action"] == action
    assert audit["question_id"] == question_id


@pytest.mark.asyncio
async def test_wait_answer_uses_the_given_question_id():
    with patch("app.core.mcp_access_runtime.emit_event", new_callable=AsyncMock) as emit:
        answer = await mcp_access_runtime._wait_answer(
            MagicMock(), room_id=ROOM, session_id=uuid.uuid4(), event_type="AGENT_QUESTION",
            content="?", metadata={}, timeout_seconds=0, question_id="card-1",
        )
    assert answer is None
    assert emit.await_args.kwargs["metadata"]["question_id"] == "card-1"


@pytest.mark.asyncio
async def test_confirm_gate_passes_its_question_id_to_the_card():
    with patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock,
                      return_value={"selected_options": ["Allow"]}) as card:
        verdict, _ = await mcp_access_runtime.confirm_risky_call(
            MagicMock(), room_id=ROOM, session_id=uuid.uuid4(), installed_item_id=ITEM,
            server="trading", tool="set_leverage", question_id="card-2",
        )
    assert verdict == "allow"
    assert card.await_args.kwargs["question_id"] == "card-2"


@pytest.mark.asyncio
async def test_audit_without_a_card_has_no_question_id():
    with patch("app.core.mcp_access_runtime.emit_event", new_callable=AsyncMock) as emit:
        await mcp_access_runtime.audit_decision(
            MagicMock(), room_id=ROOM, installed_item_id=ITEM, server="trading", tool="t",
            mode=McpAccessMode.trusted, stage="elicitation", decided_by="auto", action="accept",
        )
    assert "question_id" not in _audits(emit)[0]
