"""internal design notes E1 — the Gateway relays MCP elicitation.

The fixture MCP server and the Gateway both run under real uvicorn threads:
an ASGI test transport buffers a streamed body, which would deadlock on the
mid-call answer.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import threading
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import uvicorn

from app import config, elicitation
from app.main import app as gateway_app
from app.mcp_client import McpHttpClient

_PATH = Path(__file__).parent / "fixtures" / "elicitation_server.py"
_spec = importlib.util.spec_from_file_location("elicitation_server_e1", _PATH)
fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture)


def _serve(asgi_app) -> tuple[str, uvicorn.Server, threading.Thread]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(asgi_app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started
    return f"http://127.0.0.1:{port}", server, thread


@pytest.fixture(scope="module")
def mcp_url():
    base, server, thread = _serve(fixture.app)
    yield f"{base}/mcp"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(scope="module")
def gateway_url():
    base, server, thread = _serve(gateway_app)
    yield base
    server.should_exit = True
    thread.join(timeout=5)


# --- pure helpers ----------------------------------------------------------


def test_sse_parser_joins_multiline_data_and_skips_comments():
    parser = elicitation.SseParser()
    lines = [": keep-alive", "event: message", 'data: {"a":', "data: 1}", "", "data: not json", ""]
    out = [parser.feed_line(line) for line in lines]
    assert [item for item in out if item is not None] == [{"a": 1}]


@pytest.mark.parametrize(
    "params",
    [
        {"mode": "url", "message": "open", "url": "https://x"},
        {"message": ""},
        {"message": "x" * (elicitation.MAX_MESSAGE_CHARS + 1)},
        {"message": "q", "requestedSchema": {"type": "object", "properties": {"a": {"type": "object"}}}},
    ],
)
def test_request_params_outside_form_mode_are_refused(params):
    with pytest.raises(elicitation.ElicitationSchemaError):
        elicitation.validate_request_params(params)


def test_request_without_schema_is_a_plain_confirmation():
    message, schema = elicitation.validate_request_params({"message": "Go?"})
    assert message == "Go?"
    assert schema == {"type": "object", "properties": {}}


SCHEMA = {
    "type": "object",
    "properties": {
        "confirm": {"type": "boolean"},
        "size": {"type": "number"},
        "side": {"type": "string", "enum": ["buy", "sell"]},
    },
    "required": ["confirm"],
}


@pytest.mark.parametrize(
    "action,content,expected",
    [
        ("accept", {"confirm": True, "size": 1, "side": "buy"}, {"action": "accept", "content": {"confirm": True, "size": 1, "side": "buy"}}),
        ("decline", {"anything": 1}, {"action": "decline"}),
        ("cancel", None, {"action": "cancel"}),
    ],
)
def test_valid_answers(action, content, expected):
    assert elicitation.validate_answer(SCHEMA, action, content) == expected


@pytest.mark.parametrize(
    "content",
    [
        {"confirm": "yes"},
        {"confirm": True, "size": True},
        {"confirm": True, "side": "hold"},
        {"confirm": True, "extra": 1},
        {"size": 1},
    ],
)
def test_answers_that_do_not_fit_the_schema_are_refused(content):
    with pytest.raises(elicitation.ElicitationAnswerError):
        elicitation.validate_answer(SCHEMA, "accept", content)


# --- McpHttpClient against the fixture -------------------------------------


def test_plain_call_is_unchanged_and_declares_nothing(mcp_url):
    """Without a handler the call is what it was: the server refuses as on prod."""
    result = asyncio.run(McpHttpClient(mcp_url).call("set_leverage", {"symbol": "BTC", "leverage": 5}))
    assert result["result"]["content"][0]["text"] == fixture.REFUSAL


def test_json_answer_needs_no_stream(mcp_url):
    async def never(message, schema):  # pragma: no cover - must not be called
        raise AssertionError("no question expected")

    result = asyncio.run(McpHttpClient(mcp_url).call("get_price", {"symbol": "ETH"}, on_elicitation=never))
    assert result["result"]["content"][0]["text"] == "ETH: 100.0"


@pytest.mark.parametrize(
    "answer,text,is_error",
    [
        ({"action": "accept", "content": {"confirm": True}}, 'set_leverage done: {"confirm": true}', False),
        ({"action": "decline"}, "set_leverage not executed: decline", True),
        ({"action": "bogus"}, "set_leverage not executed: cancel", True),
    ],
)
def test_question_is_relayed_and_answered(mcp_url, answer, text, is_error):
    asked: list[tuple[str, dict]] = []

    async def handler(message, schema):
        asked.append((message, schema))
        return answer

    result = asyncio.run(
        McpHttpClient(mcp_url).call("set_leverage", {"symbol": "BTC", "leverage": 10}, on_elicitation=handler)
    )
    assert len(asked) == 1
    assert "10x" in asked[0][0]
    assert asked[0][1]["required"] == ["confirm"]
    assert result["result"]["content"][0]["text"] == text
    assert result["result"]["isError"] is is_error


def test_no_answer_in_time_is_cancel(mcp_url):
    notices: list[dict] = []

    async def slow(message, schema):
        await asyncio.sleep(5)
        return {"action": "accept", "content": {"confirm": True}}

    result = asyncio.run(
        McpHttpClient(mcp_url).call(
            "set_leverage", {"symbol": "BTC", "leverage": 2},
            on_elicitation=slow, on_notice=notices.append, elicitation_timeout_sec=0.2,
        )
    )
    assert result["result"]["content"][0]["text"] == "set_leverage not executed: cancel"
    assert notices == [{"reason": "timeout", "message": "no answer in time"}]


def test_unrenderable_form_is_declined_without_asking(mcp_url):
    notices: list[dict] = []

    async def never(message, schema):  # pragma: no cover - must not be called
        raise AssertionError("an unrenderable form must not reach the Hub")

    result = asyncio.run(
        McpHttpClient(mcp_url).call("bad_form", {}, on_elicitation=never, on_notice=notices.append)
    )
    assert result["result"]["content"][0]["text"] == "bad_form not executed: decline"
    assert notices[0]["reason"] == "unsupported_schema"


def test_other_server_requests_get_method_not_found(mcp_url):
    async def never(message, schema):  # pragma: no cover
        raise AssertionError

    result = asyncio.run(McpHttpClient(mcp_url).call("ask_sampling", {}, on_elicitation=never))
    assert result["result"]["content"][0]["text"] == "sampling answered: -32601"


# --- /v1/execute stream: true ----------------------------------------------


@pytest.fixture
def open_gateway(monkeypatch):
    """Let the Gateway reach the local fixture and skip the credit check."""

    async def no_credits(*args, **kwargs):
        return None

    monkeypatch.setattr("app.main._validate_public_endpoint", lambda endpoint, *a, **k: endpoint)
    monkeypatch.setattr("app.main._validate_endpoint", lambda endpoint, *a, **k: endpoint)
    monkeypatch.setattr("app.main.verify_call_credits", no_credits)


def _identity(user_id: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {config.GATEWAY_TOKEN}",
        "X-Legion-User-Id": user_id,
        "X-Legion-Room-Id": str(uuid4()),
    }


def _execute_body(mcp_url: str, tool: str, arguments: dict, **extra) -> dict:
    return {
        "installed_item_id": str(uuid4()),
        "custom_config": {"url": mcp_url, "auth": {"mode": "none"}},
        "tool": tool,
        "arguments": arguments,
        "stream": True,
        **extra,
    }


def _frames(response: httpx.Response):
    for line in response.iter_lines():
        if line.strip():
            yield json.loads(line)


def test_streamed_execute_round_trip(open_gateway, mcp_url, gateway_url):
    user_id = str(uuid4())
    call_id = str(uuid4())
    headers = _identity(user_id)
    with httpx.Client(timeout=15) as client, httpx.Client(timeout=15) as answer_client:
        with client.stream(
            "POST", f"{gateway_url}/v1/execute", headers=headers,
            json=_execute_body(mcp_url, "open_position", {"symbol": "ETH"}, call_id=call_id),
        ) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("application/x-ndjson")
            frames = _frames(response)
            question = next(frames)
            assert question["type"] == "elicitation"
            assert question["call_id"] == call_id
            assert question["requestedSchema"]["required"] == ["size"]
            answer_url = f"{gateway_url}/v1/execute/{call_id}/elicitations/{question['elicitation_id']}"

            # Someone else's identity cannot answer.
            stranger = answer_client.post(answer_url, headers=_identity(str(uuid4())), json={"action": "accept", "content": {"size": 1}})
            assert stranger.status_code == 404
            # An answer that does not fit the form is refused; the question stays open.
            wrong = answer_client.post(answer_url, headers=headers, json={"action": "accept", "content": {"size": "big"}})
            assert wrong.status_code == 422
            assert wrong.json()["detail"]["code"] == "elicitation_bad_answer"

            ok = answer_client.post(answer_url, headers=headers, json={"action": "accept", "content": {"size": 0.25}})
            assert ok.status_code == 200
            rest = [frame for frame in frames if frame["type"] != "heartbeat"]
            # Answering twice finds nothing waiting.
            again = answer_client.post(answer_url, headers=headers, json={"action": "decline"})
            assert again.status_code == 404
    assert rest == [{"type": "result", "result": {"content": [{"type": "text", "text": 'open_position done: {"size": 0.25}'}], "isError": False}}]
    assert len(elicitation.registry) == 0


def test_streamed_execute_reports_declined_forms(open_gateway, mcp_url, gateway_url):
    with httpx.Client(timeout=15) as client:
        with client.stream(
            "POST", f"{gateway_url}/v1/execute", headers=_identity(str(uuid4())),
            json=_execute_body(mcp_url, "bad_form", {}),
        ) as response:
            frames = [frame for frame in _frames(response) if frame["type"] != "heartbeat"]
    assert frames[0]["type"] == "elicitation_declined"
    assert frames[0]["reason"] == "unsupported_schema"
    assert frames[1]["type"] == "result"
    assert frames[1]["result"]["isError"] is True


def test_streamed_execute_sends_upstream_errors_as_a_frame(open_gateway, gateway_url):
    with httpx.Client(timeout=15) as client:
        with client.stream(
            "POST", f"{gateway_url}/v1/execute", headers=_identity(str(uuid4())),
            json=_execute_body("http://127.0.0.1:9/mcp", "get_price", {}),
        ) as response:
            assert response.status_code == 200
            frames = list(_frames(response))
    assert frames[-1]["type"] == "error"
    assert frames[-1]["detail"]["code"] == "mcp_unreachable"
    assert frames[-1]["detail"]["reached_upstream"] is False


def test_managed_stdio_is_never_offered_elicitation(monkeypatch, gateway_url):
    """The stdio bridge drops server requests: declaring the capability would hang the call."""
    seen: dict[str, object] = {}

    async def call(self, tool, arguments, *, meta=None, **elicit):
        seen["elicit"] = elicit
        return {"result": {"content": [], "isError": False}}

    async def no_credits(*args, **kwargs):
        return None

    monkeypatch.setattr("app.main.McpHttpClient.call", call)
    monkeypatch.setattr("app.main.verify_call_credits", no_credits)
    monkeypatch.setattr("app.main._validate_endpoint", lambda endpoint, *a, **k: endpoint)
    body = {
        "installed_item_id": str(uuid4()),
        "custom_config": {"runtime": {"endpoint": "http://mcp-runner:8080/mcp", "verified": True}},
        "tool": "anything",
        "stream": True,
    }
    with httpx.Client(timeout=15) as client:
        response = client.post(f"{gateway_url}/v1/execute", headers=_identity(str(uuid4())), json=body)
    frames = [json.loads(line) for line in response.text.splitlines() if line.strip()]
    assert frames[-1]["type"] == "result"
    assert seen["elicit"] == {}


def test_plain_execute_stays_json(monkeypatch, open_gateway, mcp_url, gateway_url):
    body = _execute_body(mcp_url, "get_price", {"symbol": "BTC"})
    body["stream"] = False
    with httpx.Client(timeout=15) as client:
        response = client.post(f"{gateway_url}/v1/execute", headers=_identity(str(uuid4())), json=body)
    assert response.status_code == 200
    assert response.json()["content"][0]["text"] == "BTC: 100.0"
