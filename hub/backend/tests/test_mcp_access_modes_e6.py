"""Room MCP access modes — the ``[MCP access]`` prompt hint (internal design notes E6).

Only bindings the room access mode governs (not VPS / ``managed_stdio`` policy,
not vision) can pause a call, so only they bring the hint. Pure, no database.
"""
from __future__ import annotations

import uuid

from app.core.mcp_access import prompt_hint
from app.core.mcp_gateway import McpToolBinding, mcp_access_prompt_hint


def _binding(*, slug: str | None = None, tool: str = "set_leverage", managed_stdio: bool = False) -> McpToolBinding:
    return McpToolBinding(
        installed_item_id=uuid.uuid4(), market_item_id=None, market_slug=slug, tool_name=tool,
        custom_config={"url": "https://mcp.example"}, isolation="stateless", managed_stdio=managed_stdio,
    )


def test_hint_names_the_refusal_codes_and_forbids_retry():
    text = prompt_hint()
    assert text.startswith("[MCP access]")
    assert "[mcp_declined]" in text and "[mcp_unanswered]" in text
    assert "do not retry" in text
    assert not any("\u0400" <= ch <= "\u04ff" for ch in text)


def test_link_or_market_server_gets_the_hint():
    assert mcp_access_prompt_hint({"a": _binding()}) == prompt_hint()
    assert mcp_access_prompt_hint({"a": _binding(slug="mcp-searxng", tool="search")}) == prompt_hint()


def test_no_hint_without_mode_governed_servers():
    assert mcp_access_prompt_hint({}) == ""
    assert mcp_access_prompt_hint(None) == ""
    only_policy = {
        "vps": _binding(slug="legion-vps-mcp", tool="exec"),
        "stdio": _binding(managed_stdio=True),
        "vision": _binding(slug="mcp-vision", tool="describe_image"),
    }
    assert mcp_access_prompt_hint(only_policy) == ""


def test_one_governed_server_among_policy_ones_is_enough():
    mixed = {"vps": _binding(slug="legion-vps-mcp", tool="exec"), "link": _binding()}
    assert mcp_access_prompt_hint(mixed) == prompt_hint()
    assert mcp_access_prompt_hint(list(mixed.values())) == prompt_hint()
