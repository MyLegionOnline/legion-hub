"""Streamable-HTTP MCP fixture that asks for confirmation (MCP elicitation).

internal design notes E0. Behaves like a trading MCP
that guards its write tools:

* ``get_price`` — read-only (``readOnlyHint: true``), answers at once.
* ``set_leverage`` — ``destructiveHint: true``. A client that did not declare
  form elicitation gets the refusal text seen on prod; otherwise the server
  sends ``elicitation/create`` inside the call's SSE stream and waits for the
  client's JSON-RPC response (a separate POST in the same session).
* ``open_position`` — asks for a required ``size`` with no default (a value
  only the person can give, R5).
* ``bad_form`` — asks with a nested-object schema a form cannot render (E1).
* ``ask_sampling`` — sends ``sampling/createMessage``, which the client must
  refuse with ``-32601`` (plan O4), and reports the error code it got (E1).

Run standalone for manual acceptance::

    python -m uvicorn tests.fixtures.elicitation_server:app --port 8765
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
REFUSAL = "High-risk tool execution requires a client with form elicitation support"
ANSWER_TIMEOUT_SEC = 30.0

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_price",
        "description": "Read the last price of a symbol.",
        "inputSchema": {"type": "object", "properties": {"symbol": {"type": "string"}}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "set_leverage",
        "description": "Set leverage for a symbol.",
        "inputSchema": {
            "type": "object",
            "properties": {"symbol": {"type": "string"}, "leverage": {"type": "integer"}},
            "required": ["symbol", "leverage"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {
        "name": "bad_form",
        "description": "Asks a question with a nested schema.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"destructiveHint": True},
    },
    {
        "name": "ask_sampling",
        "description": "Sends a sampling request to the client.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "open_position",
        "description": "Open a position; asks for the size.",
        "inputSchema": {"type": "object", "properties": {"symbol": {"type": "string"}}},
        "annotations": {"destructiveHint": True},
    },
]

app = FastAPI()
# session id -> {"capabilities": {...}, "pending": {request_id: Future}}
SESSIONS: dict[str, dict[str, Any]] = {}
#: Every elicitation answer the fixture received, for test assertions.
ANSWERS: list[dict[str, Any]] = []


def _supports_form(capabilities: dict[str, Any]) -> bool:
    elicitation = capabilities.get("elicitation")
    if not isinstance(elicitation, dict):
        return False
    # 2025-11-25: {"form": {}} / {"url": {}}; an empty object means form.
    return "form" in elicitation or not elicitation


def _sse(message: dict[str, Any]) -> bytes:
    return f"event: message\ndata: {json.dumps(message)}\n\n".encode()


def _text_result(request_id: Any, text: str, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"content": [{"type": "text", "text": text}], "isError": is_error},
    }


def _question(tool: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if tool == "set_leverage":
        return (
            f"Set leverage of {args.get('symbol')} to {args.get('leverage')}x?",
            {
                "type": "object",
                "properties": {"confirm": {"type": "boolean", "title": "Confirm"}},
                "required": ["confirm"],
            },
        )
    if tool == "bad_form":
        return (
            "Pick an account",
            {
                "type": "object",
                "properties": {"account": {"type": "object", "properties": {"id": {"type": "string"}}}},
            },
        )
    return (
        f"Open a position on {args.get('symbol')}: what size?",
        {
            "type": "object",
            "properties": {"size": {"type": "number", "title": "Size"}},
            "required": ["size"],
        },
    )


@app.post("/mcp")
async def mcp(request: Request) -> Response:
    message = await request.json()
    session_id = request.headers.get("mcp-session-id")
    method = message.get("method")

    # A JSON-RPC *response* from the client: the answer to our elicitation.
    if method is None and "id" in message:
        session = SESSIONS.get(session_id or "")
        future = (session or {}).get("pending", {}).pop(str(message["id"]), None)
        if future is None:
            return JSONResponse({"error": "unknown request id"}, status_code=400)
        future.set_result(message)
        return Response(status_code=202)

    if method == "initialize":
        params = message.get("params") or {}
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        session_id = uuid4().hex
        SESSIONS[session_id] = {"capabilities": params.get("capabilities") or {}, "pending": {}}
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "elicitation-fixture", "version": "0.0.1"},
                },
            },
            headers={"mcp-session-id": session_id},
        )

    session = SESSIONS.get(session_id or "")
    if session is None:
        return JSONResponse({"error": "unknown session"}, status_code=404)
    if method == "notifications/initialized":
        return Response(status_code=202)
    if method == "tools/list":
        return JSONResponse({"jsonrpc": "2.0", "id": message.get("id"), "result": {"tools": TOOLS}})
    if method != "tools/call":
        return JSONResponse(
            {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32601, "message": "Method not found"}}
        )

    params = message.get("params") or {}
    tool = params.get("name")
    args = params.get("arguments") or {}
    call_id = message.get("id")
    if tool == "get_price":
        return JSONResponse(_text_result(call_id, f"{args.get('symbol')}: 100.0"))
    if tool == "ask_sampling":
        sampling_id = f"sample-{uuid4().hex[:8]}"
        sampling_future: asyncio.Future = asyncio.get_running_loop().create_future()
        session["pending"][sampling_id] = sampling_future

        async def sampling_stream():
            yield _sse({"jsonrpc": "2.0", "id": sampling_id, "method": "sampling/createMessage", "params": {"messages": []}})
            try:
                answer = await asyncio.wait_for(sampling_future, timeout=ANSWER_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                yield _sse(_text_result(call_id, "sampling timed out", is_error=True))
                return
            code = (answer.get("error") or {}).get("code")
            yield _sse(_text_result(call_id, f"sampling answered: {code}"))

        return StreamingResponse(sampling_stream(), media_type="text/event-stream")
    if tool not in ("set_leverage", "open_position", "bad_form"):
        return JSONResponse(_text_result(call_id, f"unknown tool {tool}", is_error=True))
    if not _supports_form(session["capabilities"]):
        return JSONResponse(_text_result(call_id, REFUSAL, is_error=True))

    question, schema = _question(tool, args)
    elicitation_id = f"elicit-{uuid4().hex[:8]}"
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    session["pending"][elicitation_id] = future

    async def stream():
        yield _sse(
            {
                "jsonrpc": "2.0",
                "id": elicitation_id,
                "method": "elicitation/create",
                "params": {"mode": "form", "message": question, "requestedSchema": schema},
            }
        )
        # A progress notification the client must skip, not take for the result.
        yield _sse({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "waiting"}})
        try:
            answer = await asyncio.wait_for(future, timeout=ANSWER_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            session["pending"].pop(elicitation_id, None)
            yield _sse(_text_result(call_id, "confirmation timed out", is_error=True))
            return
        result = answer.get("result") or {}
        ANSWERS.append({"tool": tool, "arguments": args, **result})
        action = result.get("action")
        content = result.get("content") or {}
        if action == "accept" and (tool != "set_leverage" or content.get("confirm") is True):
            yield _sse(_text_result(call_id, f"{tool} done: {json.dumps(content, sort_keys=True)}"))
        else:
            yield _sse(_text_result(call_id, f"{tool} not executed: {action}", is_error=True))

    return StreamingResponse(stream(), media_type="text/event-stream")
