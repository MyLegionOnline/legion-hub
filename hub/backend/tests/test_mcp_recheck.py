"""The agent's own "Check again" for room MCP servers (mcp_recheck).

Covers the discovery fixes it relies on (a stale "checking" row no longer holds
off automatic checks; an OAuth link refreshes its token once on an auth failure)
and the session object that swaps new tools into the live lists.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from app.core import mcp_discovery, mcp_recheck
from app.core.mcp_gateway import McpCapabilityFailure, format_mcp_failure_note
from app.core.secrets.runtime import McpSecretUnavailable
from app.core.tool_offer import ToolOffer
from app.models.market import UserInstalledItem
from app.models.mcp_connection import McpConnectionSnapshot


class _Db:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot

    async def get(self, model, item_id):
        if model is McpConnectionSnapshot:
            return self.snapshot
        return None

    def add(self, value):
        if isinstance(value, McpConnectionSnapshot):
            self.snapshot = value

    async def commit(self):
        return None


def _item(auth_mode="none"):
    return UserInstalledItem(
        id=uuid4(),
        user_id=uuid4(),
        type="mcp",
        is_custom=True,
        name="GitHub mcp",
        status="active",
        custom_config={"url": "https://mcp.example.test", "auth": {"mode": auth_mode}},
    )


def _verified_body():
    return {
        "status": "verified",
        "tools": [{"name": "get_commit", "description": "Read a commit.", "inputSchema": {"type": "object"}}],
    }


def _checking(item, *, age_seconds):
    return McpConnectionSnapshot(
        installed_item_id=item.id,
        owner_id=item.user_id,
        status="checking",
        updated_at=mcp_discovery._utcnow() - timedelta(seconds=age_seconds),
    )


@pytest.mark.asyncio
async def test_fresh_checking_row_still_holds_off_an_automatic_probe():
    item = _item()
    db = _Db(_checking(item, age_seconds=1))
    mcp_discovery._last_attempt.pop(item.id, None)
    gateway = AsyncMock(return_value=_verified_body())

    with patch("app.core.mcp_discovery._gateway_post", gateway):
        status = await mcp_discovery.verify_mcp_connection(db, item, force=False)

    gateway.assert_not_awaited()
    assert status.available is False


@pytest.mark.asyncio
async def test_stale_checking_row_no_longer_needs_a_manual_check_again():
    item = _item()
    db = _Db(_checking(item, age_seconds=mcp_discovery.STALE_CHECKING_SECONDS + 5))
    mcp_discovery._last_attempt.pop(item.id, None)
    gateway = AsyncMock(return_value=_verified_body())

    with patch("app.core.mcp_discovery._gateway_post", gateway):
        status = await mcp_discovery.verify_mcp_connection(db, item, force=False)

    gateway.assert_awaited_once()
    assert status.available is True


@pytest.mark.asyncio
async def test_oauth_auth_failure_refreshes_the_token_and_probes_again():
    item = _item("oauth")
    db = _Db()
    gateway = AsyncMock(side_effect=[{"status": "error", "error": {"code": "mcp_auth_failed"}}, _verified_body()])
    refresh = AsyncMock(return_value=True)

    with (
        patch("app.core.mcp_discovery.resolve_mcp_upstream_auth", AsyncMock(return_value={"Authorization": "x"})),
        patch("app.core.mcp_discovery._gateway_post", gateway),
        patch("app.core.secrets.runtime.force_refresh_mcp_oauth_token", refresh),
    ):
        status = await mcp_discovery.verify_mcp_connection(db, item, force=True)

    refresh.assert_awaited_once()
    assert gateway.await_count == 2
    assert status.available is True


@pytest.mark.asyncio
async def test_oauth_failed_refresh_keeps_the_sign_in_error_without_a_second_probe():
    item = _item("oauth")
    gateway = AsyncMock()
    refresh = AsyncMock(return_value=False)

    with (
        patch("app.core.mcp_discovery.resolve_mcp_upstream_auth", AsyncMock(side_effect=McpSecretUnavailable())),
        patch("app.core.mcp_discovery._gateway_post", gateway),
        patch("app.core.secrets.runtime.force_refresh_mcp_oauth_token", refresh),
    ):
        status = await mcp_discovery.verify_mcp_connection(_Db(), item, force=True)

    refresh.assert_awaited_once()
    gateway.assert_not_awaited()
    assert status.last_error_code == "mcp_oauth_required"


@pytest.mark.asyncio
async def test_bearer_auth_failure_is_not_retried():
    item = _item("bearer")
    refresh = AsyncMock(return_value=True)

    with (
        patch("app.core.mcp_discovery.resolve_mcp_upstream_auth", AsyncMock(return_value={})),
        patch(
            "app.core.mcp_discovery._gateway_post",
            AsyncMock(return_value={"status": "error", "error": {"code": "mcp_auth_failed"}}),
        ),
        patch("app.core.secrets.runtime.force_refresh_mcp_oauth_token", refresh),
    ):
        status = await mcp_discovery.verify_mcp_connection(_Db(), item, force=True)

    refresh.assert_not_awaited()
    assert status.available is False


def _schema(name, size=10):
    return {"name": name, "description": "d" * size, "input_schema": {"type": "object"}}


def _recheck(rediscovered, *, tool_offer=None):
    ant: list = []
    oai: list = []
    bindings: dict = {}
    recheck = mcp_recheck.McpRecheck(
        room_id=uuid4(),
        user_id=uuid4(),
        agent_id=uuid4(),
        ant=ant,
        oai=oai,
        bindings=bindings,
        rediscover=AsyncMock(return_value=rediscovered),
        tool_offer=tool_offer,
    )
    return recheck, ant, oai, bindings


@pytest.mark.asyncio
async def test_refresh_swaps_new_tools_into_the_live_lists_in_place():
    name = "mcp__github__get_commit"
    recheck, ant, oai, bindings = _recheck(([_schema(name)], [{"type": "function"}], {name: object()}))

    added, deferred = await recheck.refresh_tools()

    assert added == [name]
    assert deferred is False
    assert [schema["name"] for schema in ant] == [name]
    assert len(oai) == 1 and name in bindings
    assert recheck.version == 1


@pytest.mark.asyncio
async def test_a_large_new_tool_set_goes_behind_load_tools():
    names = [f"mcp__github__tool_{i}" for i in range(3)]
    offer = ToolOffer(deferred=frozenset({"some_builtin"}))
    recheck, ant, _oai, _bindings = _recheck(
        ([_schema(name, 2000) for name in names], [], {name: object() for name in names}),
        tool_offer=offer,
    )

    added, deferred = await recheck.refresh_tools()

    assert deferred is True
    assert set(added) <= offer.deferred
    assert "load_tools" in {schema["name"] for schema in offer.offered(ant, "anthropic")}


@pytest.mark.asyncio
async def test_unchanged_tools_do_not_bump_the_version():
    recheck, *_ = _recheck(([], [], {}))
    await recheck.refresh_tools()
    assert recheck.version == 0


@pytest.mark.asyncio
async def test_run_reports_each_server_and_the_new_tools():
    name = "mcp__github__get_commit"
    recheck, *_ = _recheck(([_schema(name)], [], {name: object()}))
    outcomes = [
        mcp_recheck.RecheckOutcome(uuid4(), "GitHub mcp", True, "verified"),
        mcp_recheck.RecheckOutcome(uuid4(), "Drive", False, "owner_sign_in", "the owner must sign in again"),
    ]

    with patch("app.core.mcp_recheck.recheck_room_mcp", AsyncMock(return_value=outcomes)) as run:
        text = await recheck.run(SimpleNamespace(), {"server": "git"})

    assert run.await_args.kwargs["server"] == "git"
    assert "GitHub mcp: available (check passed)" in text
    assert "Drive: not available — the owner must sign in again" in text
    assert name in text


@pytest.mark.asyncio
async def test_agent_check_is_rate_limited_per_server():
    item = _item()
    mcp_recheck._last_forced.pop(item.id, None)
    unavailable = SimpleNamespace(available=False, last_error_code="mcp_unreachable", last_error=None)
    verify = AsyncMock(return_value=unavailable)
    fresh = AsyncMock(return_value=unavailable)

    with (
        patch("app.core.mcp_discovery.mcp_connection_status", AsyncMock(return_value=unavailable)),
        patch("app.core.mcp_discovery.verify_mcp_connection", verify),
        patch("app.core.mcp_discovery.fresh_mcp_connection_status", fresh),
    ):
        first = await mcp_recheck._check_link(_Db(), item, "GitHub mcp")
        second = await mcp_recheck._check_link(_Db(), item, "GitHub mcp")

    assert verify.await_count == 1
    assert verify.await_args.kwargs["force"] is True
    assert fresh.await_count == 1
    assert first.code == "mcp_unreachable"
    assert "try later" in second.remedy


def test_schema_has_both_wire_formats():
    assert mcp_recheck.recheck_schema("anthropic")["name"] == "mcp_recheck"
    assert mcp_recheck.recheck_schema("openai")["function"]["name"] == "mcp_recheck"


def test_failure_note_points_at_the_tool_only_when_offered():
    failures = [McpCapabilityFailure(uuid4(), "GitHub mcp", "mcp_unreachable", "m", "r")]
    assert "mcp_recheck" not in format_mcp_failure_note(failures)
    assert "mcp_recheck(server=" in format_mcp_failure_note(failures, recheck_tool=True)
