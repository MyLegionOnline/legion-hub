"""mcp-telegram behind the Gateway (internal design notes, stage 5)."""
from __future__ import annotations

from app import config
from app import main as gateway_main


def test_catalog_telegram_uses_its_private_bearer(monkeypatch):
    monkeypatch.setattr(config, "MCP_TELEGRAM_AUTH_TOKEN", "telegram-mcp-token")
    endpoint, token = gateway_main._endpoint_config(
        {"slug": "mcp-telegram", "internal_endpoint": "http://mcp-telegram:3000/mcp", "isolation": "tenant_aware"},
        None,
    )
    assert endpoint == "http://mcp-telegram:3000/mcp"
    assert token == "telegram-mcp-token"
    assert gateway_main._catalog_token({"slug": "mcp-telegram"}) == "telegram-mcp-token"


def test_other_catalog_items_do_not_get_the_telegram_bearer(monkeypatch):
    monkeypatch.setattr(config, "MCP_TELEGRAM_AUTH_TOKEN", "telegram-mcp-token")
    assert gateway_main._catalog_token({"slug": "mcp-other"}) is None
