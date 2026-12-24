"""internal design notes E0 — the elicitation MCP fixture itself.

Runs the fixture under a real uvicorn (an ASGI transport would buffer the SSE
stream and deadlock on the mid-call answer) and drives the raw protocol by
hand, so E1's gateway tests can rely on the fixture's behaviour.
"""

from __future__ import annotations

import importlib.util
import json
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

_PATH = Path(__file__).parent / "fixtures" / "elicitation_server.py"
_spec = importlib.util.spec_from_file_location("elicitation_server", _PATH)
fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture)


@pytest.fixture(scope="module")
def base_url():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(fixture.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(timeout=5)


HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}


def _init(client: httpx.Client, url: str, capabilities: dict) -> dict[str, str]:
    response = client.post(
        url,
        headers=HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": capabilities, "clientInfo": {"name": "t"}},
        },
    )
    assert response.json()["result"]["protocolVersion"] == "2025-11-25"
    headers = {**HEADERS, "mcp-session-id": response.headers["mcp-session-id"]}
    assert client.post(url, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    return headers


def _call(tool: str, args: dict) -> dict:
    return {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}}


def _events(response: httpx.Response):
    for line in response.iter_lines():
        if line.startswith("data:"):
            yield json.loads(line[5:].strip())


def test_tools_list_carries_annotations(base_url):
    with httpx.Client(timeout=10) as client:
        headers = _init(client, base_url, {})
        tools = client.post(base_url, headers=headers, json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"}).json()
    by_name = {tool["name"]: tool for tool in tools["result"]["tools"]}
    assert by_name["get_price"]["annotations"] == {"readOnlyHint": True}
    assert by_name["set_leverage"]["annotations"]["destructiveHint"] is True


def test_without_capability_reproduces_prod_refusal(base_url):
    with httpx.Client(timeout=10) as client:
        headers = _init(client, base_url, {})
        body = client.post(base_url, headers=headers, json=_call("set_leverage", {"symbol": "BTC", "leverage": 10})).json()
    assert body["result"]["isError"] is True
    assert body["result"]["content"][0]["text"] == fixture.REFUSAL


def test_read_tool_needs_no_question(base_url):
    with httpx.Client(timeout=10) as client:
        headers = _init(client, base_url, {"elicitation": {"form": {}}})
        body = client.post(base_url, headers=headers, json=_call("get_price", {"symbol": "BTC"})).json()
    assert body["result"]["content"][0]["text"] == "BTC: 100.0"


@pytest.mark.parametrize(
    "answer,expected_text,is_error",
    [
        ({"action": "accept", "content": {"confirm": True}}, 'set_leverage done: {"confirm": true}', False),
        ({"action": "decline"}, "set_leverage not executed: decline", True),
        ({"action": "accept", "content": {"confirm": False}}, "set_leverage not executed: accept", True),
    ],
)
def test_mid_call_question_round_trip(base_url, answer, expected_text, is_error):
    with httpx.Client(timeout=10) as client, httpx.Client(timeout=10) as answer_client:
        # The legacy empty-object capability means "form" too.
        headers = _init(client, base_url, {"elicitation": {}})
        with client.stream("POST", base_url, headers=headers, json=_call("set_leverage", {"symbol": "BTC", "leverage": 10})) as response:
            assert response.headers["content-type"].startswith("text/event-stream")
            events = _events(response)
            request = next(events)
            assert request["method"] == "elicitation/create"
            assert request["params"]["mode"] == "form"
            assert "10x" in request["params"]["message"]
            reply = answer_client.post(base_url, headers=headers, json={"jsonrpc": "2.0", "id": request["id"], "result": answer})
            assert reply.status_code == 202
            notification = next(events)
            assert notification["method"] == "notifications/message"
            final = next(events)
    assert final["id"] == 2
    assert final["result"]["isError"] is is_error
    assert final["result"]["content"][0]["text"] == expected_text


def test_required_value_question(base_url):
    with httpx.Client(timeout=10) as client, httpx.Client(timeout=10) as answer_client:
        headers = _init(client, base_url, {"elicitation": {"form": {}}})
        with client.stream("POST", base_url, headers=headers, json=_call("open_position", {"symbol": "ETH"})) as response:
            events = _events(response)
            request = next(events)
            assert request["params"]["requestedSchema"]["required"] == ["size"]
            answer_client.post(
                base_url,
                headers=headers,
                json={"jsonrpc": "2.0", "id": request["id"], "result": {"action": "accept", "content": {"size": 0.5}}},
            )
            next(events)
            final = next(events)
    assert final["result"]["content"][0]["text"] == 'open_position done: {"size": 0.5}'
