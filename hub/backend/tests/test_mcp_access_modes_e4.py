"""Room MCP access modes — ChatMaster decides in a proxy session (internal design notes E4, R6).

The one-shot ChatMaster decision before a risky call and on a server's
question in Confirm mode, its fallbacks to the person (ask_user, failure,
timeout, an answer that does not fit the form), billing to the ChatMaster
session, and that Ask / Trusted never consult ChatMaster. Fully mocked — no
database, no network.
"""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import legion_wallet, mcp_access_cm, mcp_access_runtime
from app.core.mcp_access import McpAccessMode
from app.core.mcp_access_cm import CmDecision, ProxyContext
from app.core.mcp_access_runtime import ElicitationHandler
from app.core.mcp_gateway import McpToolBinding, execute_mcp_tool
from app.models.agent import Agent
from app.models.session.cm_agent_proxy import CmAgentProxySession
from app.models.task import Task

ROOM = uuid.uuid4()
ITEM = uuid.uuid4()

YES_NO = {"type": "object", "properties": {"confirm": {"type": "boolean"}}}
NEEDS_SIZE = {
    "type": "object",
    "properties": {"size": {"type": "number"}, "ok": {"type": "boolean"}},
    "required": ["size"],
}


def _ctx() -> ProxyContext:
    task = SimpleNamespace(id=uuid.uuid4(), title="Open a 0.1 BTC long at 5x", description="Testnet only.",
                           goal_id=None, assigned_agent_id=None, state="IN_PROGRESS")
    cm_session = SimpleNamespace(id=uuid.uuid4(), tokens_in=0, tokens_out=0)
    cm_agent = SimpleNamespace(id=uuid.uuid4(), owner_id=uuid.uuid4(), llm_config={"provider": "openai", "model": "m"})
    return ProxyContext(task=task, cm_session=cm_session, cm_agent=cm_agent)


@pytest.fixture()
def quiet_events():
    with patch("app.core.mcp_access_runtime.emit_event", new_callable=AsyncMock) as emit:
        yield emit


def _audits(emit: AsyncMock) -> list[dict]:
    return [c.kwargs["metadata"] for c in emit.await_args_list if c.kwargs["event_type"] == "MCP_ACCESS_DECISION"]


# --- resolve_proxy_context ----------------------------------------------------

def _proxy_db(*, side="agent", cm_side="chat_master", same_agent=False, cm_open=True):
    agent_id, cm_agent_id = uuid.uuid4(), uuid.uuid4()
    agent_side = CmAgentProxySession(id=uuid.uuid4(), side=side, task_id=uuid.uuid4(),
                                     agent_id=agent_id, room_id=ROOM)
    cm_session = CmAgentProxySession(id=uuid.uuid4(), side=cm_side, task_id=agent_side.task_id,
                                     agent_id=agent_id if same_agent else cm_agent_id, room_id=ROOM)
    agent_side.peer_session_id = cm_session.id
    cm_agent = MagicMock(spec=Agent)
    task = MagicMock(spec=Task)
    rows = {agent_side.id: agent_side, cm_session.id: cm_session}

    async def get(model, key):
        if model is CmAgentProxySession:
            return rows.get(key)
        if model is Agent:
            return cm_agent
        if model is Task:
            return task
        return None

    db = MagicMock()
    db.get = AsyncMock(side_effect=get)
    return db, agent_side, cm_session, cm_open


@pytest.mark.asyncio
async def test_proxy_agent_side_resolves_its_chat_master():
    db, agent_side, cm_session, _ = _proxy_db()
    with patch.object(CmAgentProxySession, "is_open", new=True):
        ctx = await mcp_access_cm.resolve_proxy_context(db, agent_side.id)
    assert ctx is not None and ctx.cm_session is cm_session


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"side": "chat_master"}, {"cm_side": "agent"}, {"same_agent": True}])
async def test_chat_master_never_decides_its_own_calls(kwargs):
    db, agent_side, _, _ = _proxy_db(**kwargs)
    with patch.object(CmAgentProxySession, "is_open", new=True):
        assert await mcp_access_cm.resolve_proxy_context(db, agent_side.id) is None


@pytest.mark.asyncio
async def test_no_proxy_context_outside_an_open_proxy_session():
    db, agent_side, _, _ = _proxy_db()
    with patch.object(CmAgentProxySession, "is_open", new=False):
        assert await mcp_access_cm.resolve_proxy_context(db, agent_side.id) is None
    assert await mcp_access_cm.resolve_proxy_context(db, uuid.uuid4()) is None  # a direct-chat session
    assert await mcp_access_cm.resolve_proxy_context(db, None) is None
    assert await mcp_access_cm.resolve_proxy_context(None, uuid.uuid4()) is None
    broken = MagicMock()
    broken.get = AsyncMock(side_effect=RuntimeError("db down"))
    assert await mcp_access_cm.resolve_proxy_context(broken, uuid.uuid4()) is None


# --- decide ---------------------------------------------------------------------

async def _decide(raw, *, stage=mcp_access_cm.STAGE_PRE_CALL, schema=None, side_effect=None):
    with patch.object(mcp_access_cm, "_call_model", new_callable=AsyncMock, return_value=raw,
                      side_effect=side_effect) as call:
        decision = await mcp_access_cm.decide(
            MagicMock(), session_id=uuid.uuid4(), server="trading", tool="set_leverage",
            arguments={"leverage": 5}, stage=stage, message="Set leverage to 5x?", schema=schema, ctx=_ctx(),
        )
    return decision, call


@pytest.mark.asyncio
async def test_approve_and_deny_are_final():
    decision, call = await _decide({"verdict": "approve", "reason": "The task asks for 5x."})
    assert decision.verdict == "approve" and decision.reason == "The task asks for 5x." and decision.content is None
    request_text = call.await_args.args[3]
    assert "Open a 0.1 BTC long at 5x" in request_text and '"leverage": 5' in request_text
    decision, _ = await _decide({"verdict": "deny", "reason": "Not in the task."})
    assert decision.verdict == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [{"verdict": "ask_user", "reason": "Amount not given."}, {"verdict": "maybe"}, None])
async def test_ask_user_or_nonsense_goes_to_the_person(raw):
    decision, _ = await _decide(raw)
    assert decision is None


@pytest.mark.asyncio
async def test_a_model_failure_goes_to_the_person():
    decision, _ = await _decide(None, side_effect=RuntimeError("provider 500"))
    assert decision is None


@pytest.mark.asyncio
async def test_a_slow_model_goes_to_the_person(monkeypatch):
    monkeypatch.setattr(mcp_access_cm, "CM_DECISION_TIMEOUT_SECONDS", 0.05)

    async def slow(*_a, **_k):
        await asyncio.sleep(1)
        return {"verdict": "approve", "reason": "late"}

    with patch.object(mcp_access_cm, "_call_model", new=slow):
        decision = await mcp_access_cm.decide(
            MagicMock(), session_id=uuid.uuid4(), server="s", tool="t", arguments={},
            stage=mcp_access_cm.STAGE_PRE_CALL, ctx=_ctx(),
        )
    assert decision is None


@pytest.mark.asyncio
async def test_a_form_answer_is_checked_against_the_servers_schema():
    decision, _ = await _decide({"verdict": "approve", "reason": "ok", "content": {"size": 0.1, "ok": True}},
                                stage=mcp_access_cm.STAGE_ELICITATION, schema=NEEDS_SIZE)
    assert decision.content == {"size": 0.1, "ok": True}
    for bad in ({"ok": True}, {"size": "a lot"}, {"size": 1, "extra": 1}):
        decision, _ = await _decide({"verdict": "approve", "reason": "ok", "content": bad},
                                    stage=mcp_access_cm.STAGE_ELICITATION, schema=NEEDS_SIZE)
        assert decision is None, bad


@pytest.mark.asyncio
async def test_no_proxy_session_means_no_model_call():
    with patch.object(mcp_access_cm, "_call_model", new_callable=AsyncMock) as call:
        decision = await mcp_access_cm.decide(
            None, session_id=uuid.uuid4(), server="s", tool="t", arguments={}, stage=mcp_access_cm.STAGE_PRE_CALL,
        )
    assert decision is None
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_call_is_billed_to_the_chat_master_session():
    ctx = _ctx()
    db = MagicMock()
    db.flush = AsyncMock()
    with (
        patch("app.core.secrets.runtime.resolve_agent_secret", new_callable=AsyncMock, return_value=None),
        patch("app.core.proxy_session._call_llm", new_callable=AsyncMock,
              return_value=(None, {"verdict": "approve", "reason": "r"}, 120, 30, "m")) as llm,
        patch("app.core.token_budget.track_llm_usage") as track,
    ):
        raw = await mcp_access_cm._call_model(db, ctx, "sys", "req", NEEDS_SIZE)
    assert raw == {"verdict": "approve", "reason": "r"}
    assert llm.await_args.kwargs["tool_required"] is True
    tool = llm.await_args.kwargs["openai_tool"]["function"]["parameters"]
    assert set(tool["properties"]["content"]["properties"]) == {"size", "ok"}
    assert "required" not in tool["properties"]["content"]
    assert track.call_args.args[:3] == (ctx.cm_session, 120, 30)
    db.flush.assert_awaited()


# --- ElicitationHandler ---------------------------------------------------------

def _handler(mode: McpAccessMode, *, preapproved: bool = False) -> ElicitationHandler:
    return ElicitationHandler(
        MagicMock(), room_id=ROOM, session_id=uuid.uuid4(), installed_item_id=ITEM,
        server="trading", tool="open_position", mode=mode, preapproved=preapproved,
        arguments={"symbol": "BTCUSDT"},
    )


@pytest.mark.asyncio
async def test_confirm_question_answered_by_chat_master(quiet_events):
    handler = _handler(McpAccessMode.confirm)
    decision = CmDecision(verdict="approve", reason="Size is in the task.", content={"size": 0.1}, agent_id=uuid.uuid4())
    with (
        patch.object(mcp_access_cm, "decide", new_callable=AsyncMock, return_value=decision) as cm,
        patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock) as card,
    ):
        answer = await handler.ask("Position size?", NEEDS_SIZE)
    assert answer == {"action": "accept", "content": {"size": 0.1}}
    card.assert_not_awaited()
    assert cm.await_args.kwargs["arguments"] == {"symbol": "BTCUSDT"}
    audit = _audits(quiet_events)[0]
    assert audit["decided_by"] == "chat_master" and audit["reason"] == "Size is in the task."
    assert audit["agent_id"] == str(decision.agent_id)
    assert "symbol" not in str(audit)  # never the call's arguments
    assert handler.agent_text("ok") is None


@pytest.mark.asyncio
async def test_chat_master_decline_reaches_the_agent_with_its_reason(quiet_events):
    handler = _handler(McpAccessMode.confirm)
    with (
        patch.object(mcp_access_cm, "decide", new_callable=AsyncMock,
                     return_value=CmDecision(verdict="deny", reason="The task says testnet only.")),
        patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock) as card,
    ):
        answer = await handler.ask("Use mainnet?", YES_NO)
    assert answer == {"action": "decline"}
    card.assert_not_awaited()
    text = handler.agent_text("Declined")
    assert text.startswith("Error: [mcp_declined] ChatMaster declined 'open_position'")
    assert "The task says testnet only." in text and "The server replied: Declined" in text


@pytest.mark.asyncio
async def test_chat_master_passing_on_opens_the_card_with_the_time_left(quiet_events, monkeypatch):
    handler = _handler(McpAccessMode.confirm)
    clock = iter([100.0, 140.0])
    monkeypatch.setattr(mcp_access_runtime, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with (
        patch.object(mcp_access_cm, "decide", new_callable=AsyncMock, return_value=None),
        patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock,
                     return_value={"selected_options": ["Accept"], "content": {"size": 2}, "user_id": "u1"}) as card,
    ):
        answer = await handler.ask("Position size?", NEEDS_SIZE)
    assert answer == {"action": "accept", "content": {"size": 2}}
    assert card.await_args.kwargs["timeout_seconds"] == mcp_access_runtime.ELICITATION_TIMEOUT_SECONDS - 40
    assert _audits(quiet_events)[0]["decided_by"] == "user"


@pytest.mark.asyncio
async def test_preapproved_yes_no_needs_no_chat_master(quiet_events):
    handler = _handler(McpAccessMode.confirm, preapproved=True)
    with patch.object(mcp_access_cm, "decide", new_callable=AsyncMock) as cm:
        answer = await handler.ask("Sure?", YES_NO)
    assert answer["action"] == "accept"
    cm.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [McpAccessMode.ask, McpAccessMode.trusted])
async def test_ask_and_trusted_never_consult_chat_master(quiet_events, mode):
    handler = _handler(mode)
    with (
        patch.object(mcp_access_cm, "decide", new_callable=AsyncMock) as cm,
        patch.object(mcp_access_runtime, "_wait_answer", new_callable=AsyncMock, return_value=None) as card,
    ):
        await handler.ask("Position size?", NEEDS_SIZE)  # trusted cannot choose `size` either (R5)
    cm.assert_not_awaited()
    card.assert_awaited_once()


# --- execute_mcp_tool -----------------------------------------------------------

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
        patch("app.core.mcp_access_runtime.emit_event", new_callable=AsyncMock) as emit,
    ):
        yield emit


def _db(mode: str | None) -> MagicMock:
    db = MagicMock()
    db.scalar = AsyncMock(return_value=mode)
    db.get = AsyncMock(return_value=None)
    db.commit = AsyncMock()
    db.in_transaction = MagicMock(return_value=False)
    return db


def _binding() -> McpToolBinding:
    return McpToolBinding(
        installed_item_id=ITEM, market_item_id=None, market_slug=None, tool_name="set_leverage",
        custom_config={"url": "https://mcp.example"}, isolation="stateless", managed_stdio=False,
        annotations=None,
    )


@pytest.mark.asyncio
async def test_chat_master_approval_runs_the_call_without_a_card(hub_wallet):
    session_id = uuid.uuid4()
    with (
        patch.object(mcp_access_cm, "decide", new_callable=AsyncMock,
                     return_value=CmDecision(verdict="approve", reason="In the task.")) as cm,
        patch.object(mcp_access_runtime, "confirm_risky_call", new_callable=AsyncMock) as card,
        patch.object(mcp_access_runtime, "switch_server_to_trusted", new_callable=AsyncMock) as switch,
        patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock, return_value={"ok": True}) as post,
    ):
        await execute_mcp_tool(_binding(), uuid.uuid4(), ROOM, {"leverage": 5}, db=_db("confirm"),
                               request_id=session_id)
    card.assert_not_awaited()
    switch.assert_not_awaited()  # ChatMaster never switches the mode
    assert cm.await_args.kwargs["session_id"] == session_id
    assert cm.await_args.kwargs["arguments"] == {"leverage": 5}
    handler = post.await_args.kwargs["on_elicitation"]
    assert handler.preapproved is True and handler.mode is McpAccessMode.confirm
    audit = _audits(hub_wallet)[0]
    assert audit["stage"] == "pre_call" and audit["decided_by"] == "chat_master" and audit["action"] == "allow"


@pytest.mark.asyncio
async def test_chat_master_deny_never_calls_the_server(hub_wallet):
    with (
        patch.object(mcp_access_cm, "decide", new_callable=AsyncMock,
                     return_value=CmDecision(verdict="deny", reason="Leverage is not part of the task.")),
        patch.object(mcp_access_runtime, "confirm_risky_call", new_callable=AsyncMock) as card,
        patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock) as post,
    ):
        text = await execute_mcp_tool(_binding(), uuid.uuid4(), ROOM, {}, db=_db("confirm"),
                                      request_id=uuid.uuid4())
    assert text.startswith("Error: [mcp_declined] ChatMaster declined 'set_leverage'")
    assert "Leverage is not part of the task." in text
    card.assert_not_awaited()
    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_master_passing_on_shows_the_card(hub_wallet):
    with (
        patch.object(mcp_access_cm, "decide", new_callable=AsyncMock, return_value=None),
        patch.object(mcp_access_runtime, "confirm_risky_call", new_callable=AsyncMock,
                     return_value=("deny", "u")) as card,
        patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock) as post,
    ):
        text = await execute_mcp_tool(_binding(), uuid.uuid4(), ROOM, {}, db=_db("confirm"),
                                      request_id=uuid.uuid4())
    card.assert_awaited_once()
    post.assert_not_awaited()
    assert text.startswith("Error: [mcp_declined] the user declined")
    assert _audits(hub_wallet)[0]["decided_by"] == "user"
