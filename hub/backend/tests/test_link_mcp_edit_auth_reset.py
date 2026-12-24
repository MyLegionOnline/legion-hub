"""Editing a link MCP drops sign-in state that no longer fits the new config."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.api.v1.user_installed_items import _reset_link_auth_on_edit
from app.models.market import UserInstalledItem

OAUTH_DONE = {
    "mode": "oauth",
    "issuer": "https://mcp.example.com",
    "resource": "https://mcp.example.com/mcp",
    "client_ref": None,
    "scope": None,
    "expires_at": None,
    "needs_reauth": False,
}


class _Db:
    def __init__(self):
        self.deleted: list[str] = []

    async def execute(self, statement, *_args, **_kwargs):
        sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        self.deleted.append(sql)


def _item() -> UserInstalledItem:
    return UserInstalledItem(id=uuid4(), user_id=uuid4(), type="mcp", is_custom=True, name="x")


def _purposes(db: _Db) -> set[str]:
    found: set[str] = set()
    for sql in db.deleted:
        for name in ("MCP_AUTH_HEADER", "MCP_OAUTH_REFRESH", "MCP_OAUTH_CLIENT_SECRET"):
            if name in sql or name.lower() in sql:
                found.add(name)
    return found


@pytest.mark.asyncio
async def test_rename_keeps_oauth_login():
    db = _Db()
    config = {"url": "https://mcp.example.com/mcp", "auth": OAUTH_DONE}
    result = await _reset_link_auth_on_edit(db, _item(), config, dict(config))
    assert result["auth"] == OAUTH_DONE
    assert db.deleted == []


@pytest.mark.asyncio
async def test_edit_form_naming_only_the_mode_keeps_stored_oauth_block():
    db = _Db()
    old = {"url": "https://mcp.example.com/mcp", "auth": OAUTH_DONE}
    new = {"url": "https://mcp.example.com/mcp", "auth": {"mode": "oauth"}}
    result = await _reset_link_auth_on_edit(db, _item(), old, new)
    assert result == old
    assert db.deleted == []


@pytest.mark.asyncio
async def test_oauth_url_path_change_asks_to_sign_in_again():
    db = _Db()
    old = {"url": "https://mcp.example.com/mcp", "auth": OAUTH_DONE}
    new = {"url": "https://mcp.example.com/v2/mcp", "auth": {"mode": "oauth"}}
    result = await _reset_link_auth_on_edit(db, _item(), old, new)
    assert result["auth"] == {"mode": "oauth", "needs_reauth": False}
    assert "MCP_OAUTH_REFRESH" in _purposes(db)


@pytest.mark.asyncio
async def test_oauth_url_on_new_origin_asks_to_sign_in_again():
    db = _Db()
    old = {"url": "https://mcp.example.com/mcp", "auth": OAUTH_DONE}
    new = {"url": "https://other.example.org/mcp", "auth": OAUTH_DONE}
    result = await _reset_link_auth_on_edit(db, _item(), old, new)
    assert result["auth"] == {"mode": "oauth", "needs_reauth": False}
    assert _purposes(db) == {"MCP_AUTH_HEADER", "MCP_OAUTH_REFRESH"}


@pytest.mark.asyncio
async def test_oauth_to_bearer_drops_oauth_tokens():
    db = _Db()
    old = {"url": "https://mcp.example.com/mcp", "auth": OAUTH_DONE}
    new = {"url": "https://mcp.example.com/mcp", "auth": {"mode": "bearer"}}
    result = await _reset_link_auth_on_edit(db, _item(), old, new)
    assert result["auth"] == {"mode": "bearer"}
    assert _purposes(db) == {"MCP_AUTH_HEADER", "MCP_OAUTH_REFRESH"}


@pytest.mark.asyncio
async def test_bearer_to_none_unbinds_header():
    db = _Db()
    old = {"url": "https://mcp.example.com/mcp", "auth": {"mode": "bearer"}}
    new = {"url": "https://mcp.example.com/mcp"}
    result = await _reset_link_auth_on_edit(db, _item(), old, new)
    assert "auth" not in result
    assert _purposes(db) == {"MCP_AUTH_HEADER"}


@pytest.mark.asyncio
async def test_bearer_to_oauth_seeds_login_and_unbinds_header():
    db = _Db()
    old = {"url": "https://mcp.example.com/mcp", "auth": {"mode": "bearer"}}
    new = {"url": "https://mcp.example.com/mcp", "auth": {"mode": "oauth", "needs_reauth": False}}
    result = await _reset_link_auth_on_edit(db, _item(), old, new)
    assert result["auth"] == {"mode": "oauth", "needs_reauth": False}
    assert _purposes(db) == {"MCP_AUTH_HEADER"}


@pytest.mark.asyncio
async def test_bearer_url_change_keeps_header():
    db = _Db()
    old = {"url": "https://mcp.example.com/mcp", "auth": {"mode": "bearer"}}
    new = {"url": "https://fixed.example.com/mcp", "auth": {"mode": "bearer"}}
    result = await _reset_link_auth_on_edit(db, _item(), old, new)
    assert result == new
    assert db.deleted == []
