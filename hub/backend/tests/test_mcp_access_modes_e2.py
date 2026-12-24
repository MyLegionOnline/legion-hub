"""MCP access modes — stage E2: storage, API and tool annotations.

internal design notes. Unit part runs anywhere; the
``db`` part needs a PostgreSQL ``*_test`` database (``DATABASE_URL``).
"""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from app.core import mcp_discovery
from app.core.mcp_access import sanitize_tool_annotations
from app.models import Room, RoomUserLink, User
from app.models.market import RoomMcpAccess, RoomMcpServer, UserInstalledItem
from app.models.mcp_connection import McpConnectionSnapshot


# ---------------------------------------------------------------------------
# Unit: annotation hints
# ---------------------------------------------------------------------------


def test_sanitize_keeps_known_boolean_hints_only():
    raw = {
        "get_price": {"readOnlyHint": True, "title": "x", "destructiveHint": "no"},
        "set_leverage": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
        "empty": {"title": "nothing useful"},
        5: {"readOnlyHint": True},
        "bad": ["readOnlyHint"],
    }
    assert sanitize_tool_annotations(raw) == {
        "get_price": {"readOnlyHint": True},
        "set_leverage": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    }
    assert sanitize_tool_annotations(raw, names=["set_leverage"]) == {
        "set_leverage": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    }
    assert sanitize_tool_annotations(None) == {}
    assert sanitize_tool_annotations([1, 2]) == {}


class _Db:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot

    async def get(self, model, item_id):
        return self.snapshot if model is McpConnectionSnapshot else None

    def add(self, value):
        if isinstance(value, McpConnectionSnapshot):
            self.snapshot = value

    async def commit(self):
        return None


def _link_item():
    return UserInstalledItem(
        id=uuid4(), user_id=uuid4(), type="mcp", is_custom=True, name="Trading",
        custom_config={"url": "https://mcp.example.test", "auth": {"mode": "none"}},
    )


_TOOLS = [
    {"name": "get_price", "description": "read", "inputSchema": {"type": "object"}},
    {"name": "set_leverage", "description": "write", "inputSchema": {"type": "object"}},
]


@pytest.mark.asyncio
async def test_link_check_stores_annotations_outside_the_fingerprint():
    item = _link_item()
    db = _Db()
    gateway = AsyncMock(return_value={
        "status": "verified",
        "tools": _TOOLS,
        "annotations": {
            "get_price": {"readOnlyHint": True},
            "set_leverage": {"destructiveHint": True},
            "ghost": {"readOnlyHint": True},
        },
    })
    with patch("app.core.mcp_discovery._gateway_post", gateway):
        status = await mcp_discovery.verify_mcp_connection(db, item, force=True)

    assert status.available is True
    assert db.snapshot.tool_annotations == {
        "get_price": {"readOnlyHint": True},
        "set_leverage": {"destructiveHint": True},
    }
    assert all("annotations" not in tool for tool in db.snapshot.tools_snapshot)
    # R4: the fingerprint is the one of the bare tools — changed hints never
    # send an existing connection to "Recheck required".
    assert db.snapshot.tool_fingerprint == mcp_discovery._tools_fingerprint(_TOOLS)
    assert status.tool_annotations == db.snapshot.tool_annotations


@pytest.mark.asyncio
async def test_old_snapshot_without_annotations_reads_as_no_hints():
    item = _link_item()
    db = _Db()
    gateway = AsyncMock(return_value={"status": "verified", "tools": _TOOLS})
    with patch("app.core.mcp_discovery._gateway_post", gateway):
        await mcp_discovery.verify_mcp_connection(db, item, force=True)
    db.snapshot.tool_annotations = None  # a row checked before E2
    status = await mcp_discovery.mcp_connection_status(db, item, snapshot=db.snapshot)
    assert status.available is True
    assert status.tool_annotations == {}


@pytest.mark.asyncio
async def test_failed_check_and_invalidation_drop_annotations():
    item = _link_item()
    db = _Db()
    ok = AsyncMock(return_value={
        "status": "verified", "tools": _TOOLS, "annotations": {"get_price": {"readOnlyHint": True}},
    })
    with patch("app.core.mcp_discovery._gateway_post", ok):
        await mcp_discovery.verify_mcp_connection(db, item, force=True)
    assert db.snapshot.tool_annotations
    await mcp_discovery.invalidate_mcp_snapshot(db, item.id, owner_id=item.user_id)
    assert db.snapshot.tool_annotations is None


def test_binding_annotations_do_not_change_identity():
    from app.core.mcp_gateway import McpToolBinding

    item_id = uuid4()
    a = McpToolBinding(item_id, None, "s", "t", None, None, annotations={"readOnlyHint": True})
    b = McpToolBinding(item_id, None, "s", "t", None, None)
    assert a == b and hash(a) == hash(b)


@pytest.mark.asyncio
async def test_runtime_delete_drops_access_rows():
    from app.api.v1.personal_mcps import _finish_runtime_delete

    statements: list[str] = []

    class Db:
        async def execute(self, stmt):
            statements.append(str(stmt))

    runtime = SimpleNamespace(installed_item_id=uuid4())
    item = SimpleNamespace(status="active")
    await _finish_runtime_delete(runtime, item, uuid4(), Db())
    assert any(s.startswith("DELETE FROM room_mcp_access") for s in statements)


# ---------------------------------------------------------------------------
# DB: table, API, cleanup
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def sessions():
    url = os.environ.get("DATABASE_URL")
    if not url or not (make_url(url).database or "").endswith("_test"):
        pytest.skip("DATABASE_URL must point to a PostgreSQL database ending in _test")

    schema = f"mcp_access_{uuid4().hex}"
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest.fixture
def quiet_events(monkeypatch):
    emitted = AsyncMock()
    monkeypatch.setattr("app.core.events.emit_event", emitted)
    return emitted


async def _world(db, *, servers=("srv-a", "srv-b")):
    user = User(email=f"{uuid4().hex}@example.test", hashed_password="x")
    db.add(user)
    await db.flush()
    room = Room(name="access", creator_id=user.id)
    db.add(room)
    await db.flush()
    db.add(RoomUserLink(room_id=room.id, user_id=user.id))
    items = {}
    for slug in servers:
        item = UserInstalledItem(
            user_id=user.id, type="mcp", name=slug, market_slug=slug, status="active", is_custom=False,
        )
        db.add(item)
        await db.flush()
        db.add(RoomMcpServer(room_id=room.id, user_installed_item_id=item.id, added_by=user.id))
        items[slug] = item
    await db.commit()
    return user, room, items


async def _listed_modes(db, room, user):
    from app.api.v1.rooms import list_room_mcp_servers

    with patch("app.api.v1.rooms.mcp_connection_status", AsyncMock(return_value=None)):
        out = await list_room_mcp_servers(room.id, db, user)
    return {row.name: row.access_mode.mode for row in out}


@pytest.mark.db
@pytest.mark.asyncio
async def test_no_row_lists_ask_and_put_changes_it(sessions, quiet_events):
    from app.api.v1.rooms import set_room_mcp_server_access
    from app.schemas.mcp_connection import McpAccessModeIn

    async with sessions() as db:
        user, room, items = await _world(db)
        assert await _listed_modes(db, room, user) == {"srv-a": "ask", "srv-b": "ask"}

        out = await set_room_mcp_server_access(room.id, items["srv-a"].id, McpAccessModeIn(mode="confirm"), db, user)
        assert out.mode == "confirm"
        assert await _listed_modes(db, room, user) == {"srv-a": "confirm", "srv-b": "ask"}
        row = await db.get(RoomMcpAccess, (room.id, items["srv-a"].id))
        assert row.updated_by == user.id

        event = quiet_events.await_args.kwargs
        assert event["event_type"] == "ROOM_MCP_ACCESS_CHANGED"
        assert event["metadata"]["mode"] == "confirm"
        assert event["metadata"]["previous_mode"] == "ask"
        assert event["metadata"]["decided_by"] == "user"

        # The same mode again: saved, but no second history entry.
        quiet_events.reset_mock()
        await set_room_mcp_server_access(room.id, items["srv-a"].id, McpAccessModeIn(mode="confirm"), db, user)
        quiet_events.assert_not_awaited()

        await set_room_mcp_server_access(room.id, items["srv-a"].id, McpAccessModeIn(mode="trusted"), db, user)
        assert (await _listed_modes(db, room, user))["srv-a"] == "trusted"


@pytest.mark.db
@pytest.mark.asyncio
async def test_put_access_rejections(sessions, quiet_events):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from app.api.v1.rooms import set_room_mcp_server_access
    from app.schemas.mcp_connection import McpAccessModeIn

    with pytest.raises(ValidationError):
        McpAccessModeIn(mode="full")

    async with sessions() as db:
        user, room, _items = await _world(db)
        _other, _r, other_items = await _world(db, servers=("srv-x",))
        with pytest.raises(HTTPException) as exc:
            await set_room_mcp_server_access(room.id, other_items["srv-x"].id, McpAccessModeIn(mode="trusted"), db, user)
        assert exc.value.status_code == 403

        loose = UserInstalledItem(user_id=user.id, type="mcp", name="loose", market_slug="loose",
                                  status="active", is_custom=False)
        db.add(loose)
        await db.commit()
        with pytest.raises(HTTPException) as exc:
            await set_room_mcp_server_access(room.id, loose.id, McpAccessModeIn(mode="trusted"), db, user)
        assert exc.value.status_code == 409
        assert await db.get(RoomMcpAccess, (room.id, loose.id)) is None
        quiet_events.assert_not_awaited()


@pytest.mark.db
@pytest.mark.asyncio
async def test_unassign_drops_mode_and_reassign_starts_from_ask(sessions, quiet_events):
    from app.api.v1.rooms import assign_room_mcp_server, set_room_mcp_server_access, unassign_room_mcp_server
    from app.schemas.mcp_connection import McpAccessModeIn

    async with sessions() as db:
        user, room, items = await _world(db)
        await set_room_mcp_server_access(room.id, items["srv-a"].id, McpAccessModeIn(mode="trusted"), db, user)
        await unassign_room_mcp_server(room.id, items["srv-a"].id, db, user)
        assert await db.get(RoomMcpAccess, (room.id, items["srv-a"].id)) is None
        await assign_room_mcp_server(room.id, items["srv-a"].id, db, user)
        assert (await _listed_modes(db, room, user))["srv-a"] == "ask"


@pytest.mark.db
@pytest.mark.asyncio
async def test_check_constraint_rejects_unknown_mode(sessions):
    from sqlalchemy.exc import IntegrityError

    async with sessions() as db:
        user, room, items = await _world(db)
        db.add(RoomMcpAccess(room_id=room.id, user_installed_item_id=items["srv-a"].id, mode="full"))
        with pytest.raises(IntegrityError):
            await db.commit()


@pytest.mark.db
@pytest.mark.asyncio
async def test_market_tool_bindings_carry_annotations(sessions, monkeypatch):
    from app.core.mcp_gateway import room_mcp_tools

    monkeypatch.setattr(
        "app.core.mcp_gateway._gateway_get",
        AsyncMock(return_value={
            "tools": [
                {"name": "get_price", "description": "d", "inputSchema": {}},
                {"name": "set_leverage", "description": "d", "inputSchema": {}},
            ],
            "annotations": {"get_price": {"readOnlyHint": True}, "set_leverage": {"destructiveHint": True}},
        }),
    )
    monkeypatch.setattr("app.core.mcp_gateway.emit_event", AsyncMock())
    monkeypatch.setattr("app.core.mcp_credits.get_wallet_balance_mcr", AsyncMock(return_value=10**9))

    async with sessions() as db:
        user, room, _items = await _world(db, servers=("srv-a",))
        _ant, _oai, bindings = await room_mcp_tools(room.id, user.id, db, agent_id=None)
    by_tool = {b.tool_name: b.annotations for b in bindings.values()}
    assert by_tool == {"get_price": {"readOnlyHint": True}, "set_leverage": {"destructiveHint": True}}
