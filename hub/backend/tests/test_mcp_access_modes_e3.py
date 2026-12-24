"""Room MCP access modes — Hub decisions (internal design notes E3).

The confirm gate before a risky tool, the answers to a server's questions per
mode (R5 auto-accept, confirm coverage, the person's form card), the texts the
agent gets, "Allow All" (R7) and the streamed Gateway call. Fully mocked — no
database, no network.
"""
from __future__ import annotations

import functools
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core import legion_wallet, mcp_access, mcp_access_runtime
from app.core.mcp_access import McpAccessMode
from app.core.mcp_access_runtime import ElicitationHandler
from app.core.mcp_gateway import McpToolBinding, _gateway_post_streamed, execute_mcp_tool

ROOM = uuid.uuid4()
ITEM = uuid.uuid4()

YES_NO = {"type": "object", "properties": {"confirm": {"type": "boolean"}}}
NEEDS_SIZE = {
    "type": "object",
    "properties": {"size": {"type": "number"}, "ok": {"type": "boolean"}},
    "required": ["size"],
}


def _handler(mode: McpAccessMode, *, preapproved: bool = False) -> ElicitationHandler:
    return ElicitationHandler(
        MagicMock(), room_id=ROOM, session_id=uuid.uuid4(), installed_item_id=ITEM,
        server="trading", tool="set_leverage", mode=mode, preapproved=preapproved,
    )


@pytest.fixture()
def quiet_events():
    with patch("app.core.mcp_access_runtime.emit_event", new_callable=AsyncMock) as emit:
        yield emit


def _audits(emit: AsyncMock) -> list[dict]:
    return [c.kwargs["metadata"] for c in emit.await_args_list if c.kwargs["event_type"] == "MCP_ACCESS_DECISION"]


# --- ElicitationHandler -----------------------------------------------------

@pytest.mark.asyncio
async def test_trusted_auto_accepts_without_a_card(quiet_events):
    handler = _handler(McpAccessMode.trusted)
    with patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock) as card:
        answer = await handler.ask("Set leverage to 10x?", YES_NO)
    assert answer == {"action": "accept", "content": {"confirm": True}}
    card.assert_not_awaited()
    assert _audits(quiet_events)[0]["decided_by"] == "auto"
    assert handler.agent_text("ok") is None


@pytest.mark.asyncio
async def test_trusted_asks_the_person_for_a_value_it_cannot_choose(quiet_events):
    handler = _handler(McpAccessMode.trusted)
    reply = {"selected_options": ["Accept"], "content": {"size": 2.5}, "user_id": str(uuid.uuid4())}
    with patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock, return_value=reply) as card:
        answer = await handler.ask("Position size?", NEEDS_SIZE)
    assert answer == {"action": "accept", "content": {"size": 2.5}}
    assert card.await_args.kwargs["event_type"] == "MCP_ELICITATION"
    meta = card.await_args.kwargs["metadata"]
    assert meta["requestedSchema"] == NEEDS_SIZE and meta["server"] == "trading"
    assert _audits(quiet_events)[0]["decided_by"] == "user"


@pytest.mark.asyncio
async def test_confirm_covers_a_yes_no_question_after_the_pre_call_approval(quiet_events):
    handler = _handler(McpAccessMode.confirm, preapproved=True)
    with patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock) as card:
        answer = await handler.ask("Really?", YES_NO)
    assert answer["action"] == "accept"
    card.assert_not_awaited()
    assert _audits(quiet_events)[0]["decided_by"] == "pre_call_approval"


@pytest.mark.asyncio
async def test_confirm_without_approval_asks_and_a_decline_reaches_the_agent(quiet_events):
    handler = _handler(McpAccessMode.confirm)
    with patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock,
                      return_value={"selected_options": ["Decline"]}):
        answer = await handler.ask("Really?", YES_NO)
    assert answer == {"action": "decline"}
    text = handler.agent_text("User declined")
    assert text.startswith("Error: [mcp_declined] the user declined 'set_leverage' on MCP server 'trading'")
    assert "The server replied: User declined" in text


@pytest.mark.asyncio
async def test_ask_mode_unanswered_card_cancels(quiet_events):
    handler = _handler(McpAccessMode.ask)
    with patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock, return_value=None):
        answer = await handler.ask("Really?", YES_NO)
    assert answer == {"action": "cancel"}
    assert handler.agent_text("").startswith("Error: [mcp_unanswered]")
    assert _audits(quiet_events)[0]["decided_by"] == "timeout"


@pytest.mark.asyncio
async def test_ask_mode_still_asks_even_for_a_yes_no(quiet_events):
    handler = _handler(McpAccessMode.ask, preapproved=True)
    with patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock,
                      return_value={"selected_options": ["Accept"], "content": {"confirm": True}}) as card:
        answer = await handler.ask("Really?", YES_NO)
    card.assert_awaited_once()
    assert answer == {"action": "accept", "content": {"confirm": True}}


@pytest.mark.asyncio
async def test_an_accept_with_a_bad_form_is_sent_as_decline(quiet_events):
    handler = _handler(McpAccessMode.ask)
    with patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock,
                      return_value={"selected_options": ["Accept"], "content": {"size": "many"}}):
        answer = await handler.ask("Position size?", NEEDS_SIZE)
    assert answer == {"action": "decline"}


@pytest.mark.asyncio
async def test_a_form_the_hub_cannot_show_is_declined(quiet_events):
    handler = _handler(McpAccessMode.trusted)
    nested = {"type": "object", "properties": {"a": {"type": "object"}}}
    answer = await handler.ask("?", nested)
    assert answer == {"action": "decline"}
    assert handler.agent_text("").startswith("Error: [mcp_elicitation_unsupported]")


@pytest.mark.asyncio
async def test_gateway_timeout_notice_is_unanswered(quiet_events):
    handler = _handler(McpAccessMode.ask)
    await handler.gateway_declined({"type": "elicitation_declined", "reason": "timeout"})
    assert handler.unanswered
    assert _audits(quiet_events)[0]["decided_by"] == "gateway"


def test_answer_content_validation():
    assert mcp_access.validate_answer_content(NEEDS_SIZE, {"size": 1}) == {"size": 1}
    for bad in ({}, {"size": "x"}, {"size": 1, "extra": 1}):
        with pytest.raises(mcp_access.ElicitationSchemaError):
            mcp_access.validate_answer_content(NEEDS_SIZE, bad)


def test_answer_summary_cuts_long_strings():
    summary = mcp_access.summarize_answer({"note": "x" * 500, "ok": True})
    assert summary["ok"] is True and len(summary["note"]) == mcp_access.AUDIT_STRING_CHARS + 1


# --- confirm gate and Allow All ---------------------------------------------

@pytest.mark.asyncio
async def test_confirm_card_verdicts(quiet_events):
    kwargs = dict(room_id=ROOM, session_id=uuid.uuid4(), installed_item_id=ITEM, server="trading", tool="t")
    for reply, expected in (
        ({"selected_options": ["Allow"]}, "allow"),
        ({"selected_options": ["Allow All"], "user_id": "u"}, "allow_all"),
        ({"selected_options": ["Deny"]}, "deny"),
        ({}, "deny"),
        (None, "timeout"),
    ):
        with patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock, return_value=reply) as card:
            verdict, _user = await mcp_access_runtime.confirm_risky_call(MagicMock(), **kwargs)
        assert verdict == expected
        labels = [o["label"] for o in card.await_args.kwargs["metadata"]["questions"][0]["options"]]
        assert labels == ["Allow", "Allow All", "Deny"]


@pytest.mark.asyncio
async def test_allow_all_switches_this_server_to_trusted(quiet_events):
    from app.models.market import RoomMcpAccess

    db = MagicMock()
    db.get = AsyncMock(return_value=None)
    db.commit = AsyncMock()
    user_id = str(uuid.uuid4())
    ok = await mcp_access_runtime.switch_server_to_trusted(
        db, room_id=ROOM, installed_item_id=ITEM, server="trading", user_id=user_id,
    )
    assert ok
    row = db.add.call_args.args[0]
    assert isinstance(row, RoomMcpAccess) and row.mode == "trusted" and str(row.updated_by) == user_id
    event = quiet_events.await_args.kwargs
    assert event["event_type"] == "ROOM_MCP_ACCESS_CHANGED"
    assert event["metadata"]["decided_by"] == "approval_card" and event["metadata"]["previous_mode"] == "ask"


# --- execute_mcp_tool ---------------------------------------------------------

@pytest.fixture()
def hub_wallet(monkeypatch):
    monkeypatch.setattr(legion_wallet, "MCP_CREDITS_WALLET", "hub")
    with (
        patch("app.core.mcp_credits.resolve_price_mcr", new_callable=AsyncMock, return_value=0),
        patch("app.core.mcp_credits.reserve_call", new_callable=AsyncMock),
        patch("app.core.mcp_credits.settle_call", new_callable=AsyncMock),
        patch("app.core.mcp_credits.refund_call", new_callable=AsyncMock),
        patch("app.core.mcp_gateway._legion_account_id", new_callable=AsyncMock, return_value=None),
        patch("app.core.secrets.room_secrets.resolve_room_mcp_auth_header", new_callable=AsyncMock,
              return_value=None),
        patch("app.core.mcp_gateway._apply_mcp_result_safety_net", new=AsyncMock(side_effect=lambda r, **_: r)),
        patch("app.core.mcp_access_runtime.emit_event", new_callable=AsyncMock),
    ):
        yield


def _db(mode: str | None) -> MagicMock:
    db = MagicMock()
    db.scalar = AsyncMock(return_value=mode)
    db.get = AsyncMock(return_value=None)
    db.commit = AsyncMock()
    db.in_transaction = MagicMock(return_value=False)
    return db


def _binding(annotations=None, *, managed_stdio: bool = False) -> McpToolBinding:
    return McpToolBinding(
        installed_item_id=ITEM, market_item_id=None, market_slug=None, tool_name="set_leverage",
        custom_config={"url": "https://mcp.example"}, isolation="stateless", managed_stdio=managed_stdio,
        annotations=annotations,
    )


@pytest.mark.asyncio
async def test_confirm_deny_never_calls_the_server(hub_wallet):
    with (
        patch.object(mcp_access_runtime, "confirm_risky_call", new_callable=AsyncMock, return_value=("deny", "u")),
        patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock) as post,
    ):
        text = await execute_mcp_tool(_binding(), uuid.uuid4(), ROOM, {}, db=_db("confirm"))
    assert text.startswith("Error: [mcp_declined] the user declined 'set_leverage'")
    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirm_timeout_is_unanswered(hub_wallet):
    with (
        patch.object(mcp_access_runtime, "confirm_risky_call", new_callable=AsyncMock,
                     return_value=("timeout", None)),
        patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock) as post,
    ):
        text = await execute_mcp_tool(_binding(), uuid.uuid4(), ROOM, {}, db=_db("confirm"))
    assert text.startswith("Error: [mcp_unanswered]")
    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirm_skips_a_read_only_tool(hub_wallet):
    with (
        patch.object(mcp_access_runtime, "confirm_risky_call", new_callable=AsyncMock) as gate,
        patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock, return_value={"price": 1}) as post,
    ):
        text = await execute_mcp_tool(_binding({"readOnlyHint": True}), uuid.uuid4(), ROOM, {}, db=_db("confirm"))
    gate.assert_not_awaited()
    assert json.loads(text) == {"price": 1}
    handler = post.await_args.kwargs["on_elicitation"]
    assert handler.mode is McpAccessMode.confirm and handler.preapproved is False


@pytest.mark.asyncio
async def test_confirm_allow_preapproves_and_allow_all_makes_it_trusted(hub_wallet):
    for verdict, mode in (("allow", McpAccessMode.confirm), ("allow_all", McpAccessMode.trusted)):
        with (
            patch.object(mcp_access_runtime, "confirm_risky_call", new_callable=AsyncMock,
                         return_value=(verdict, "u")),
            patch.object(mcp_access_runtime, "switch_server_to_trusted", new_callable=AsyncMock,
                         return_value=True) as switch,
            patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock, return_value={"ok": True}) as post,
        ):
            await execute_mcp_tool(_binding(), uuid.uuid4(), ROOM, {}, db=_db("confirm"))
        handler = post.await_args.kwargs["on_elicitation"]
        assert handler.preapproved is True and handler.mode is mode
        assert switch.await_count == (1 if verdict == "allow_all" else 0)


@pytest.mark.asyncio
async def test_ask_mode_has_no_gate_and_a_declined_question_is_told_to_the_agent(hub_wallet):
    async def fake_post(path, user_id, room_id, payload, **kwargs):
        handler = kwargs["on_elicitation"]
        handler.declined_by = "user"
        return {"content": [{"type": "text", "text": "Cancelled by user"}]}

    with (
        patch.object(mcp_access_runtime, "confirm_risky_call", new_callable=AsyncMock) as gate,
        patch("app.core.mcp_gateway._gateway_post", new=fake_post),
    ):
        text = await execute_mcp_tool(_binding(), uuid.uuid4(), ROOM, {}, db=_db(None))
    gate.assert_not_awaited()
    assert text.startswith("Error: [mcp_declined]")
    assert "Cancelled by user" in text


@pytest.mark.asyncio
async def test_managed_stdio_and_no_db_are_not_streamed(hub_wallet):
    with patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock, return_value={"ok": True}) as post:
        await execute_mcp_tool(_binding({"readOnlyHint": True}), uuid.uuid4(), ROOM, {})
    assert "on_elicitation" not in post.await_args.kwargs


# --- streamed Gateway call --------------------------------------------------

def _ndjson(*frames: dict) -> bytes:
    return b"".join(json.dumps(f).encode() + b"\n" for f in frames)


@pytest.fixture()
def gateway(monkeypatch):
    """Route the module's httpx clients to an in-memory Gateway."""
    state: dict = {"answers": [], "execute_body": None, "frames": b"", "ctype": "application/x-ndjson"}

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/execute"):
            state["execute_body"] = json.loads(request.content)
            return httpx.Response(200, content=state["frames"], headers={"content-type": state["ctype"]})
        state["answers"].append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "accepted"})

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=transport))
    return state


@pytest.mark.asyncio
async def test_stream_answers_a_question_and_returns_the_result(gateway):
    gateway["frames"] = _ndjson(
        {"type": "heartbeat"},
        {"type": "elicitation", "call_id": "c1", "elicitation_id": "e1", "message": "Sure?",
         "requestedSchema": YES_NO},
        {"type": "result", "result": {"content": [{"type": "text", "text": "done"}]}},
    )
    handler = MagicMock()
    handler.ask = AsyncMock(return_value={"action": "accept", "content": {"confirm": True}})
    result = await _gateway_post_streamed(
        "/v1/execute", uuid.uuid4(), ROOM, {"tool": "t"},
        extra_headers=None, timeout=None, legion_key=None, handler=handler,
    )
    assert result == {"content": [{"type": "text", "text": "done"}]}
    assert gateway["execute_body"]["stream"] is True
    handler.ask.assert_awaited_once_with("Sure?", YES_NO)
    assert gateway["answers"] == [
        ("/v1/execute/c1/elicitations/e1", {"action": "accept", "content": {"confirm": True}})
    ]


@pytest.mark.asyncio
async def test_stream_error_frame_raises_like_a_plain_call(gateway):
    detail = {"code": "mcp_rpc_error", "reached_upstream": True}
    gateway["frames"] = _ndjson({"type": "error", "status_code": 502, "detail": detail})
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await _gateway_post_streamed(
            "/v1/execute", uuid.uuid4(), ROOM, {}, extra_headers=None, timeout=None, legion_key=None,
            handler=MagicMock(),
        )
    assert caught.value.response.status_code == 502
    assert caught.value.response.json()["detail"] == detail


@pytest.mark.asyncio
async def test_stream_reports_gateway_declines_and_accepts_a_json_gateway(gateway):
    gateway["frames"] = _ndjson(
        {"type": "elicitation_declined", "call_id": "c1", "reason": "timeout"},
        {"type": "result", "result": {"ok": 1}},
    )
    handler = MagicMock()
    handler.gateway_declined = AsyncMock()
    assert await _gateway_post_streamed(
        "/v1/execute", uuid.uuid4(), ROOM, {}, extra_headers=None, timeout=None, legion_key=None, handler=handler,
    ) == {"ok": 1}
    handler.gateway_declined.assert_awaited_once()

    gateway["frames"], gateway["ctype"] = json.dumps({"ok": 2}).encode(), "application/json"
    assert await _gateway_post_streamed(
        "/v1/execute", uuid.uuid4(), ROOM, {}, extra_headers=None, timeout=None, legion_key=None, handler=handler,
    ) == {"ok": 2}


# --- answer endpoint ----------------------------------------------------------

def _member_db() -> MagicMock:
    db = MagicMock()
    found = MagicMock()
    found.scalars.return_value.first.return_value = object()
    db.execute = AsyncMock(return_value=found)
    return db


@pytest.mark.asyncio
async def test_answer_endpoint_checks_the_form_and_the_room():
    from fastapi import HTTPException

    from app.api.v1.rooms import QuestionAnswerIn, answer_agent_question
    from app.core import ask_user_registry as reg

    user = MagicMock(id=uuid.uuid4())
    qid = str(uuid.uuid4())
    pq = reg.register(qid, uuid.uuid4(), ROOM, {"requestedSchema": NEEDS_SIZE})
    try:
        with pytest.raises(HTTPException) as bad:
            await answer_agent_question(ROOM, qid, QuestionAnswerIn(selected_options=["Accept"], content={}),
                                        db=_member_db(), current_user=user)
        assert bad.value.status_code == 422 and not pq.event.is_set()

        with pytest.raises(HTTPException) as other_room:
            await answer_agent_question(uuid.uuid4(), qid, QuestionAnswerIn(selected_options=["Decline"]),
                                        db=_member_db(), current_user=user)
        assert other_room.value.status_code == 404 and not pq.event.is_set()

        await answer_agent_question(ROOM, qid, QuestionAnswerIn(selected_options=["Accept"], content={"size": 3}),
                                    db=_member_db(), current_user=user)
        assert pq.event.is_set()
        assert pq.answer["content"] == {"size": 3} and pq.answer["user_id"] == str(user.id)
    finally:
        reg.expire(qid)
