"""The call context a tenant-aware MCP gets
(internal design notes, stage 4).

The Hub reads the room's name and, for a task of a pipeline run, the
pipeline's name, and sends them to the Gateway in the body of
``/v1/execute``; the Gateway hands them on in ``_meta``. A stateless MCP is
not told. Fully mocked — no database.
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.core import legion_wallet
from app.core.mcp_gateway import CALL_CONTEXT_NAME_MAX, McpToolBinding, _context_name, execute_mcp_tool


@pytest.fixture()
def hub_wallet(monkeypatch):
    monkeypatch.setattr(legion_wallet, "MCP_CREDITS_WALLET", "hub")
    with (
        patch("app.core.mcp_credits.resolve_price_mcr", new_callable=AsyncMock, return_value=0),
        patch("app.core.mcp_credits.reserve_call", new_callable=AsyncMock),
        patch("app.core.mcp_credits.settle_call", new_callable=AsyncMock),
        patch("app.core.mcp_credits.refund_call", new_callable=AsyncMock),
        patch("app.core.mcp_gateway._legion_account_id", new_callable=AsyncMock, return_value="acct-1"),
    ):
        yield


def _binding(isolation: str) -> McpToolBinding:
    return McpToolBinding(installed_item_id=uuid.uuid4(), market_item_id=uuid.uuid4(), market_slug="mcp-telegram",
                          tool_name="send_message", custom_config=None, isolation=isolation, managed_stdio=False)


@pytest.mark.asyncio
async def test_a_tenant_aware_call_carries_the_room_and_pipeline_names(hub_wallet):
    context = {"room_name": "Blog", "pipeline_name": "Nightly report"}
    room_id, session_id = uuid.uuid4(), uuid.uuid4()
    with (
        patch("app.core.mcp_gateway._call_context", new_callable=AsyncMock, return_value=context) as lookup,
        patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock, return_value={"ok": True}) as post,
    ):
        await execute_mcp_tool(_binding("tenant_aware"), uuid.uuid4(), room_id, {"text": "done"},
                               request_id=session_id)
    lookup.assert_awaited_once_with(room_id, session_id)
    payload = post.await_args.args[3]
    assert payload["context"] == context
    # The account still goes in the header, not in the body.
    assert "account_id" not in payload["context"]
    assert post.await_args.kwargs["extra_headers"]["X-Legion-Account-Id"] == "acct-1"


@pytest.mark.asyncio
async def test_a_stateless_call_is_not_told_the_room(hub_wallet):
    with (
        patch("app.core.mcp_gateway._call_context", new_callable=AsyncMock) as lookup,
        patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock, return_value={"ok": True}) as post,
    ):
        await execute_mcp_tool(_binding("stateless"), uuid.uuid4(), uuid.uuid4(), {})
    lookup.assert_not_awaited()
    assert "context" not in post.await_args.args[3]


@pytest.mark.asyncio
async def test_no_context_sends_no_field(hub_wallet):
    with (
        patch("app.core.mcp_gateway._call_context", new_callable=AsyncMock, return_value=None),
        patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock, return_value={"ok": True}) as post,
    ):
        await execute_mcp_tool(_binding("tenant_aware"), uuid.uuid4(), uuid.uuid4(), {})
    assert "context" not in post.await_args.args[3]


@pytest.mark.asyncio
async def test_an_unreadable_context_does_not_stop_the_call(hub_wallet):
    def broken_factory():
        raise RuntimeError("database is down")

    with (
        patch("app.core.mcp_credits._short_session_factory", return_value=broken_factory),
        patch("app.core.mcp_gateway._gateway_post", new_callable=AsyncMock, return_value={"ok": True}) as post,
    ):
        result = await execute_mcp_tool(_binding("tenant_aware"), uuid.uuid4(), uuid.uuid4(), {})
    assert not result.startswith("Error")
    assert "context" not in post.await_args.args[3]


def test_a_name_becomes_one_short_line():
    assert _context_name("  Room\n<b>x</b>\t end  ") == "Room <b>x</b> end"
    assert _context_name("\u041a\u043e\u043c\u043d\u0430\u0442\u0430 🚀") == "\u041a\u043e\u043c\u043d\u0430\u0442\u0430 🚀"
    long = _context_name("y" * 300)
    assert long is not None and len(long) == CALL_CONTEXT_NAME_MAX == 100
    assert _context_name(" \n ") is None and _context_name(None) is None
