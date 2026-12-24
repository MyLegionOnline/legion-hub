"""Tool annotation hints travel next to the tools, outside the fingerprint.

internal design notes E2 (R3/R4).
"""

from __future__ import annotations

import json
from uuid import uuid4

from fastapi.testclient import TestClient

from app import config
from app import mcp_client
from app.main import app

_RAW_TOOLS = [
    {
        "name": "get_price",
        "description": "read",
        "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True, "title": "Price", "openWorldHint": "yes"},
    },
    {
        "name": "set_leverage",
        "description": "write",
        "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {"name": "plain", "description": "", "inputSchema": {"type": "object"}},
]


def test_extract_keeps_only_boolean_hints():
    hints = mcp_client.extract_annotations(_RAW_TOOLS)
    assert hints == {
        "get_price": {"readOnlyHint": True},
        "set_leverage": {"readOnlyHint": False, "destructiveHint": True},
    }


def test_extract_never_raises_on_garbage():
    assert mcp_client.extract_annotations(None) == {}
    assert mcp_client.extract_annotations([1, {"name": 5}, {"name": "bad name", "annotations": {"readOnlyHint": True}}]) == {}
    assert mcp_client.extract_annotations([{"name": "x", "annotations": []}]) == {}


def test_normalized_tools_and_fingerprint_ignore_annotations():
    with_hints = mcp_client.normalize_tools(_RAW_TOOLS)
    without = mcp_client.normalize_tools([{k: v for k, v in tool.items() if k != "annotations"} for tool in _RAW_TOOLS])
    assert all("annotations" not in tool for tool in with_hints)
    assert mcp_client.tools_fingerprint(with_hints) == mcp_client.tools_fingerprint(without)


class _Response:
    headers = {"mcp-session-id": "hints"}

    def __init__(self, body: dict):
        self.status_code = 200
        self.content = json.dumps(body).encode()
        self.text = self.content.decode()

    def json(self):
        return json.loads(self.text)


class _FixtureClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, endpoint, *, json, headers):
        if json["method"] == "initialize":
            return _Response({"result": {"protocolVersion": "2025-03-26"}})
        if json["method"] == "notifications/initialized":
            return _Response({})
        return _Response({"result": {"tools": _RAW_TOOLS}})


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {config.GATEWAY_TOKEN}",
        "X-Legion-User-Id": str(uuid4()),
        "X-Legion-Room-Id": str(uuid4()),
    }


def test_discover_returns_annotations_outside_tools(monkeypatch):
    monkeypatch.setattr(mcp_client.httpx, "AsyncClient", lambda **kwargs: _FixtureClient())
    with TestClient(app) as client:
        response = client.post(
            "/v1/tools/discover",
            headers=_headers(),
            json={
                "installed_item_id": str(uuid4()),
                "custom_config": {"url": "https://fixture.example/mcp", "auth": {"mode": "none"}},
            },
        )
    body = response.json()
    assert body["status"] == "verified"
    assert body["annotations"] == {
        "get_price": {"readOnlyHint": True},
        "set_leverage": {"readOnlyHint": False, "destructiveHint": True},
    }
    assert all("annotations" not in tool for tool in body["tools"])
    plain = [{k: v for k, v in tool.items() if k != "annotations"} for tool in _RAW_TOOLS]
    assert body["fingerprint"] == mcp_client.tools_fingerprint(mcp_client.normalize_tools(plain))


def test_list_tools_returns_annotations(monkeypatch):
    monkeypatch.setattr(mcp_client.httpx, "AsyncClient", lambda **kwargs: _FixtureClient())
    config_json = json.dumps({"url": "https://fixture.example/mcp", "auth": {"mode": "none"}})
    with TestClient(app) as client:
        response = client.get(
            "/v1/tools",
            headers=_headers(),
            params={"installed_item_id": str(uuid4()), "custom_config": config_json},
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert {tool["name"] for tool in body["tools"]} == {"get_price", "set_leverage", "plain"}
    assert body["annotations"]["set_leverage"] == {"readOnlyHint": False, "destructiveHint": True}
    assert "plain" not in body["annotations"]
