"""tools/list ceilings: 512 tools, 1 MiB snapshot, long descriptions cut, named reasons."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import config
from app import mcp_client
from app.main import app


def _tools(count: int, *, description: str = "", schema: dict | None = None) -> list[dict]:
    return [
        {"name": f"tool_{idx}", "description": description, "inputSchema": schema or {"type": "object"}}
        for idx in range(count)
    ]


def test_four_hundred_tools_pass():
    """An exchange API with 404 tools (the trading-mcp case) is accepted."""

    assert len(mcp_client.normalize_tools(_tools(404))) == 404


def test_too_many_tools_names_count_and_limit():
    with pytest.raises(HTTPException) as exc_info:
        mcp_client.normalize_tools(_tools(mcp_client._MAX_TOOLS + 1))
    detail = exc_info.value.detail
    assert detail["code"] == "mcp_too_many_tools"
    assert detail["reason"] == "tool_count"
    assert detail["actual"] == mcp_client._MAX_TOOLS + 1
    assert detail["limit"] == mcp_client._MAX_TOOLS


def test_long_description_is_cut_not_rejected():
    tools = mcp_client.normalize_tools(_tools(1, description="\u044f" * 3000))  # 6000 bytes
    encoded = tools[0]["description"].encode("utf-8")
    assert len(encoded) <= mcp_client._MAX_DESCRIPTION_BYTES
    assert tools[0]["description"] == "\u044f" * (mcp_client._MAX_DESCRIPTION_BYTES // 2)


def test_snapshot_over_ceiling_reports_size():
    big = {"type": "object", "description": "x" * 30000}
    with pytest.raises(HTTPException) as exc_info:
        mcp_client.normalize_tools(_tools(40, schema=big))
    detail = exc_info.value.detail
    assert detail["code"] == "mcp_tools_too_large"
    assert detail["reason"] == "snapshot_size"
    assert detail["actual"] > detail["limit"] == mcp_client._MAX_SNAPSHOT_BYTES


def test_duplicate_name_names_the_tool():
    with pytest.raises(HTTPException) as exc_info:
        mcp_client.normalize_tools(_tools(1) + _tools(1))
    detail = exc_info.value.detail
    assert detail["code"] == "mcp_bad_response"
    assert detail["reason"] == "duplicate_tool_name"
    assert detail["tool"] == "tool_0"


def test_invalid_name_is_not_echoed():
    with pytest.raises(HTTPException) as exc_info:
        mcp_client.normalize_tools([{"name": "bad name <script>", "inputSchema": {}}])
    detail = exc_info.value.detail
    assert detail["reason"] == "tool_name"
    assert "tool" not in detail


def test_discover_returns_reason_and_numbers(monkeypatch):
    class Response:
        headers = {"mcp-session-id": "limits"}

        def __init__(self, body: dict):
            self.status_code = 200
            self.content = json.dumps(body).encode()
            self.text = self.content.decode()

        def json(self):
            return json.loads(self.text)

    class FixtureClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, *, json, headers):
            if json["method"] == "initialize":
                return Response({"result": {"protocolVersion": "2025-03-26"}})
            if json["method"] == "notifications/initialized":
                return Response({})
            return Response({"result": {"tools": _tools(mcp_client._MAX_TOOLS + 3)}})

    monkeypatch.setattr(mcp_client.httpx, "AsyncClient", lambda **kwargs: FixtureClient())
    with TestClient(app) as client:
        response = client.post(
            "/v1/tools/discover",
            headers={
                "Authorization": f"Bearer {config.GATEWAY_TOKEN}",
                "X-Legion-User-Id": str(uuid4()),
                "X-Legion-Room-Id": str(uuid4()),
            },
            json={
                "installed_item_id": str(uuid4()),
                "custom_config": {"url": "https://fixture.example/mcp", "auth": {"mode": "none"}},
            },
        )
    body = response.json()
    assert body["status"] == "error"
    assert body["error"]["code"] == "mcp_too_many_tools"
    assert body["error"]["reason"] == "tool_count"
    assert body["error"]["actual"] == mcp_client._MAX_TOOLS + 3
    assert body["error"]["limit"] == mcp_client._MAX_TOOLS
    assert body["error"]["retryable"] is False
