from __future__ import annotations

import asyncio
import json
import hashlib
import logging
import re
from datetime import date
from typing import Any, Awaitable, Callable

import httpx
from fastapi import HTTPException

from app import config
from app.elicitation import (
    ACTIONS as _ELICITATION_ACTIONS,
    ELICITATION_CAPABILITIES,
    ELICITATION_PROTOCOL_VERSION,
    ElicitationSchemaError,
    SseParser,
    validate_request_params,
)

logger = logging.getLogger("mcp_gateway.mcp_client")

#: Asks the Hub a server's question: ``(message, requestedSchema)`` →
#: ``{"action": "accept"|"decline"|"cancel", "content": {...}}``.
ElicitationHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
#: Told about a question the Gateway declined itself (a form it cannot relay).
ElicitationNotice = Callable[[dict[str, Any]], None]


_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,255}$")
#: Tool metadata ceilings. MCP tools reach an agent deferred (a catalogue line
#: each, schemas on load_tools), so a large server is affordable; 512 tools and
#: 1 MiB cover real catalogues such as an exchange API (404 tools, ~415 KB).
#: Hub re-checks the same numbers in app.core.mcp_discovery.
_MAX_TOOLS = 512
#: A longer description is cut to this many UTF-8 bytes, never rejected.
_MAX_DESCRIPTION_BYTES = 4096
_MAX_SCHEMA_BYTES = 32 * 1024
_MAX_SNAPSHOT_BYTES = 1024 * 1024
_CLIENT_PROTOCOL_VERSION = "2025-03-26"
_STREAMABLE_PROTOCOL_START = date(2025, 3, 26)
_STATELESS_PROTOCOL_CUTOFF = date(2026, 7, 28)
_SAFE_MESSAGES = {
    "mcp_auth_failed": "MCP server authentication failed",
    "mcp_unreachable": "MCP server is unavailable",
    "mcp_protocol_error": "MCP server protocol validation failed",
    "mcp_bad_response": "MCP server returned an invalid response",
    "mcp_too_many_tools": "MCP server lists more tools than allowed",
    "mcp_tools_too_large": "MCP tool metadata is larger than allowed",
    "mcp_http_error": "MCP server returned an HTTP error",
    "mcp_secret_unavailable": "MCP authorization is not configured",
    "mcp_bad_request": "MCP request was invalid",
    "mcp_rpc_error": "MCP tool call failed",
}


def _mcp_headers(token: str | None, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    if extra:
        headers.update(extra)
    return headers


def _protocol_headers(version: str | None) -> dict[str, str]:
    """Return the Streamable HTTP protocol header for session requests."""

    if not isinstance(version, str) or not version:
        return {}
    try:
        if date.fromisoformat(version) < _STREAMABLE_PROTOCOL_START:
            return {}
    except ValueError:
        return {}
    return {"MCP-Protocol-Version": version}


def _uses_initialized_notification(version: str) -> bool:
    """Keep the 2025 session lifecycle while supporting the 2026 stateless one."""

    try:
        return date.fromisoformat(version) < _STATELESS_PROTOCOL_CUTOFF
    except ValueError:
        # Unknown versions should retain the established session lifecycle;
        # this is the safer compatibility choice for older upstreams.
        return True


#: Structured ``detail`` so Hub's credit ledger (internal design notes
#: Stage 4) can tell "our side never reached the MCP, refund" apart from
#: "the MCP itself returned an error, settle" without parsing prose. Every
#: raise in this module goes through here — no bare string details.
#: ``reason``/``actual``/``limit``/``tool`` say which tools/list check failed,
#: so the person sees "404 tools, limit 512" instead of "invalid response".
#: ``reason`` is one of TOOLS_REJECT_REASONS; ``tool`` is a name that already
#: passed _TOOL_NAME, never free upstream text.
def _mcp_error(
    code: str,
    message: str,
    *,
    reached_upstream: bool,
    status_code: int = 502,
    reason: str | None = None,
    actual: int | None = None,
    limit: int | None = None,
    tool: str | None = None,
) -> HTTPException:
    detail: dict[str, Any] = {
        "code": code,
        "reached_upstream": reached_upstream,
        "message": _SAFE_MESSAGES.get(code, message),
    }
    if reason is not None:
        detail["reason"] = reason
    if actual is not None:
        detail["actual"] = actual
    if limit is not None:
        detail["limit"] = limit
    if tool is not None and _TOOL_NAME.fullmatch(tool):
        detail["tool"] = tool
    return HTTPException(status_code=status_code, detail=detail)


#: Why tools/list metadata was refused; Hub maps each to its own remedy.
TOOLS_REJECT_REASONS = frozenset({
    "tools_not_list",
    "tool_count",
    "tool_not_object",
    "tool_name",
    "duplicate_tool_name",
    "description_type",
    "input_schema",
    "input_schema_size",
    "snapshot_size",
})


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _auth_error(response: httpx.Response, *, reached_upstream: bool) -> HTTPException:
    """A 401/403 that carries its ``WWW-Authenticate`` challenge out of band.

    The challenge is upstream-controlled data, so it is attached as an
    attribute rather than added to ``detail``: discovery reads it to tell an
    OAuth login apart from a wrong token (internal design notes Stage 0), and it
    never reaches a client through the response body.
    """

    error = _mcp_error(
        "mcp_auth_failed", "MCP server authentication failed", reached_upstream=reached_upstream
    )
    error.www_authenticate = response.headers.get("www-authenticate")
    return error


def _decode_response(response: httpx.Response) -> dict[str, Any] | list[Any]:
    if len(response.content) > config.MAX_RESPONSE_BYTES:
        raise _mcp_error(
            "mcp_bad_response", "MCP response exceeds the configured size limit", reached_upstream=True
        )
    try:
        return response.json()
    except ValueError:
        # Streamable HTTP servers may return one JSON-RPC object in an SSE
        # data frame. Keep the transport adapter tolerant of both forms.
        for line in response.text.splitlines():
            if line.startswith("data:"):
                try:
                    return json.loads(line[5:].strip())
                except ValueError:
                    continue
    raise _mcp_error("mcp_bad_response", "MCP returned an invalid JSON response", reached_upstream=True)


def _raise_for_call_status(response: httpx.Response) -> None:
    """HTTP status of the request after the handshake: it reached the server."""
    if response.status_code in {401, 403}:
        raise _auth_error(response, reached_upstream=True)
    if 300 <= response.status_code < 400:
        raise _mcp_error("mcp_http_error", "MCP server returned an HTTP error", reached_upstream=True)
    if response.status_code >= 400:
        raise _mcp_error("mcp_http_error", "MCP server returned an HTTP error", reached_upstream=True)


async def _read_capped(response: httpx.Response) -> None:
    """Read a streamed JSON body; ``_decode_response`` enforces the size cap."""
    await response.aread()


def _raise_for_rpc_error(result: dict[str, Any] | list[Any], *, phase: str = "call") -> None:
    """Turn a JSON-RPC ``error`` object into the matching structured code.

    ``-32601``/``-32602`` (unknown method / invalid params) mean the request
    we built was malformed — our fault, refunded. Any other JSON-RPC error is
    the upstream tool genuinely failing after accepting the call — settled.
    """
    if not isinstance(result, dict) or not result.get("error"):
        return
    error = result["error"]
    rpc_code = error.get("code") if isinstance(error, dict) else None
    if phase == "handshake":
        raise _mcp_error("mcp_protocol_error", "MCP handshake failed", reached_upstream=True)
    if rpc_code in (-32601, -32602):
        raise _mcp_error("mcp_bad_request", "MCP request was invalid", reached_upstream=True)
    raise _mcp_error("mcp_rpc_error", "MCP tool call failed", reached_upstream=True)


def _json_depth(value: Any, *, current: int = 0) -> int:
    if isinstance(value, dict):
        return max([current, *(_json_depth(child, current=current + 1) for child in value.values())])
    if isinstance(value, list):
        return max([current, *(_json_depth(child, current=current + 1) for child in value)])
    return current


def normalize_tools(tools: Any) -> list[dict[str, Any]]:
    """Validate external tool metadata before it can cross the Gateway boundary."""

    def bad(reason: str, *, tool: str | None = None, actual: int | None = None, limit: int | None = None):
        return _mcp_error(
            "mcp_bad_response",
            "MCP tool metadata is invalid",
            reached_upstream=True,
            reason=reason,
            tool=tool,
            actual=actual,
            limit=limit,
        )

    if not isinstance(tools, list):
        raise bad("tools_not_list")
    if len(tools) > _MAX_TOOLS:
        raise _mcp_error(
            "mcp_too_many_tools",
            "MCP tools payload is too large",
            reached_upstream=True,
            reason="tool_count",
            actual=len(tools),
            limit=_MAX_TOOLS,
        )
    if not tools:
        raise _mcp_error("mcp_protocol_error", "MCP server returned no tools", reached_upstream=True)

    normalized: list[dict[str, Any]] = []
    names: set[str] = set()
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            raise bad("tool_not_object")
        name = tool["name"]
        if len(name.encode("utf-8")) > 255 or not _TOOL_NAME.fullmatch(name):
            raise bad("tool_name")
        if name in names:
            raise bad("duplicate_tool_name", tool=name)
        names.add(name)

        description = tool.get("description", "")
        if description is None:
            description = ""
        if not isinstance(description, str):
            raise bad("description_type", tool=name)
        description = "".join(
            char
            for char in description
            if (ord(char) >= 0x20 and ord(char) != 0x7F) or char in {"\n", "\r", "\t"}
        )
        description = _truncate_utf8(description, _MAX_DESCRIPTION_BYTES)

        input_schema = tool.get("inputSchema", tool.get("input_schema", {}))
        if not isinstance(input_schema, dict) or _json_depth(input_schema) > 20:
            raise bad("input_schema", tool=name)
        try:
            schema_json = json.dumps(input_schema, ensure_ascii=False, separators=(",", ":"))
            json.dumps(input_schema, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise bad("input_schema", tool=name) from exc
        schema_bytes = len(schema_json.encode("utf-8"))
        if schema_bytes > _MAX_SCHEMA_BYTES:
            raise bad("input_schema_size", tool=name, actual=schema_bytes, limit=_MAX_SCHEMA_BYTES)
        normalized.append({"name": name, "description": description, "inputSchema": input_schema})

    normalized.sort(key=lambda tool: tool["name"])
    try:
        snapshot_json = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise bad("input_schema") from exc
    snapshot_bytes = len(snapshot_json.encode("utf-8"))
    if snapshot_bytes > _MAX_SNAPSHOT_BYTES:
        raise _mcp_error(
            "mcp_tools_too_large",
            "MCP tool metadata is too large",
            reached_upstream=True,
            reason="snapshot_size",
            actual=snapshot_bytes,
            limit=_MAX_SNAPSHOT_BYTES,
        )
    return normalized


#: MCP tool annotation hints the Hub reads (internal design notes
#: R3/R4). Booleans only; anything else a server sends is dropped. They travel
#: next to the tool list, never inside it, so they are not part of the
#: fingerprint and a changed hint does not ask for a recheck.
ANNOTATION_HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")


def extract_annotations(tools: Any) -> dict[str, dict[str, bool]]:
    """``{tool name: {hint: bool}}`` from a raw ``tools/list`` result.

    Never raises: a malformed entry just has no annotations (the Hub then
    treats the tool as risky, fail closed).
    """
    out: dict[str, dict[str, bool]] = {}
    if not isinstance(tools, list):
        return out
    for tool in tools[:_MAX_TOOLS]:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        raw = tool.get("annotations")
        if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name) or not isinstance(raw, dict):
            continue
        hints = {key: raw[key] for key in ANNOTATION_HINTS if isinstance(raw.get(key), bool)}
        if hints:
            out[name] = hints
    return out


def tools_fingerprint(tools: list[dict[str, Any]]) -> str:
    canonical = json.dumps(tools, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


class McpHttpClient:
    def __init__(
        self,
        endpoint: str,
        *,
        token: str | None = None,
        timeout_sec: float | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.timeout_sec = timeout_sec or config.REQUEST_TIMEOUT_SEC
        #: Annotation hints of the last ``tools()`` listing (outside the tools).
        self.last_annotations: dict[str, dict[str, bool]] = {}

    async def request(self, method: str, params: dict[str, Any] | None = None, *, meta: dict[str, str] | None = None) -> dict[str, Any] | list[Any]:
        request_params = dict(params or {})
        if meta:
            request_params["_meta"] = dict(meta)
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": request_params}
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_sec,
                follow_redirects=False,
            ) as client:
                response = await client.post(self.endpoint, json=payload, headers=_mcp_headers(self.token))
        except httpx.RequestError as exc:
            raise _mcp_error("mcp_unreachable", "MCP server is unavailable", reached_upstream=False) from exc
        if response.status_code in {401, 403}:
            raise _auth_error(response, reached_upstream=False)
        if 300 <= response.status_code < 400:
            raise _mcp_error("mcp_http_error", "MCP server returned an HTTP error", reached_upstream=True)
        if response.status_code >= 400:
            raise _mcp_error(
                "mcp_http_error", f"MCP server returned HTTP {response.status_code}", reached_upstream=True
            )
        result = _decode_response(response)
        _raise_for_rpc_error(result)
        return result

    async def _session_request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        meta: dict[str, str] | None = None,
        on_elicitation: ElicitationHandler | None = None,
        on_notice: ElicitationNotice | None = None,
        elicitation_timeout_sec: float | None = None,
    ) -> dict[str, Any] | list[Any]:
        """Initialize a streamable-HTTP MCP session, then issue one request.

        With ``on_elicitation`` the session declares form elicitation and the
        request's SSE stream is read message by message, so a server can ask
        the person a question in the middle of the call
        (internal design notes E1). Without it the call is
        exactly what it always was: no capabilities, protocol 2025-03-26.
        """
        elicit = on_elicitation is not None
        client_version = ELICITATION_PROTOCOL_VERSION if elicit else _CLIENT_PROTOCOL_VERSION
        init_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": client_version,
                "capabilities": dict(ELICITATION_CAPABILITIES) if elicit else {},
                "clientInfo": {"name": "legion-mcp-gateway", "version": "0.1.0"},
            },
        }
        request_params = dict(params or {})
        if meta:
            request_params["_meta"] = dict(meta)
        payload = {"jsonrpc": "2.0", "id": 2, "method": method, "params": request_params}
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_sec,
                follow_redirects=False,
            ) as client:
                init_response = await client.post(
                    self.endpoint,
                    json=init_payload,
                    headers=_mcp_headers(
                        self.token,
                        _protocol_headers(client_version),
                    ),
                )
                if init_response.status_code >= 400:
                    # The tool-call frame was never sent — this failed during
                    # session setup, so it never reached the upstream tool.
                    if init_response.status_code in {401, 403}:
                        raise _auth_error(init_response, reached_upstream=False)
                    raise _mcp_error(
                        "mcp_http_error",
                        "MCP server returned an HTTP error",
                        reached_upstream=False,
                    )
                if 300 <= init_response.status_code < 400:
                    raise _mcp_error(
                        "mcp_http_error",
                        "MCP server returned an HTTP error",
                        reached_upstream=True,
                    )
                init_result = _decode_response(init_response)
                # Keep direct tools/call callers' existing RPC error
                # classification; discovery maps these non-contract codes to
                # the safe mcp_protocol_error response.
                _raise_for_rpc_error(init_result, phase="initialize")
                if not isinstance(init_result, dict) or not isinstance(init_result.get("result"), dict):
                    raise _mcp_error(
                        "mcp_protocol_error", "MCP initialize response is invalid", reached_upstream=True
                    )
                negotiated_version = init_result["result"].get(
                    "protocolVersion", client_version
                )
                if not isinstance(negotiated_version, str) or not negotiated_version:
                    raise _mcp_error(
                        "mcp_protocol_error", "MCP initialize response is invalid", reached_upstream=True
                    )
                session_id = init_response.headers.get("mcp-session-id")
                session_headers = _protocol_headers(negotiated_version)
                if session_id:
                    session_headers["mcp-session-id"] = session_id
                headers = _mcp_headers(self.token, session_headers)
                if _uses_initialized_notification(negotiated_version):
                    initialized_response = await client.post(
                        self.endpoint,
                        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                        headers=headers,
                    )
                    if initialized_response.status_code in {401, 403}:
                        raise _auth_error(initialized_response, reached_upstream=True)
                    if initialized_response.status_code >= 400:
                        raise _mcp_error(
                            "mcp_http_error",
                            "MCP server returned an HTTP error",
                            reached_upstream=True,
                        )
                if elicit:
                    result = await self._streamed_request(
                        client,
                        headers,
                        payload,
                        on_elicitation=on_elicitation,
                        on_notice=on_notice,
                        elicitation_timeout_sec=elicitation_timeout_sec or config.MCP_ELICITATION_TIMEOUT_SEC,
                    )
                else:
                    response = await client.post(self.endpoint, json=payload, headers=headers)
                    _raise_for_call_status(response)
                    result = _decode_response(response)
        except httpx.RequestError as exc:
            raise _mcp_error("mcp_unreachable", "MCP server is unavailable", reached_upstream=False) from exc
        _raise_for_rpc_error(result, phase="handshake" if method == "tools/list" else "call")
        return result

    async def _streamed_request(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        payload: dict[str, Any],
        *,
        on_elicitation: ElicitationHandler,
        on_notice: ElicitationNotice | None,
        elicitation_timeout_sec: float,
    ) -> dict[str, Any] | list[Any]:
        """Send ``payload`` and read its answer, relaying the server's requests.

        A JSON body is the result as before. An SSE body is read event by
        event: ``elicitation/create`` goes to ``on_elicitation`` and its answer
        back to the server as a JSON-RPC response in the same session;
        ``ping`` is answered; any other server request gets ``-32601`` (plan
        O4); notifications are skipped; the response carrying our id ends it.
        httpx's read timeout counts only while reading, so the wait for the
        person (bounded by ``elicitation_timeout_sec``) does not trip it.
        """
        request_id = payload["id"]
        async with client.stream("POST", self.endpoint, json=payload, headers=headers) as response:
            if response.status_code >= 300:
                await response.aread()
                _raise_for_call_status(response)
            content_type = response.headers.get("content-type", "")
            if not content_type.lower().startswith("text/event-stream"):
                await _read_capped(response)
                return _decode_response(response)

            parser = SseParser()
            received = 0
            async for line in response.aiter_lines():
                received += len(line.encode("utf-8")) + 1
                if received > config.MAX_RESPONSE_BYTES:
                    raise _mcp_error(
                        "mcp_bad_response",
                        "MCP response exceeds the configured size limit",
                        reached_upstream=True,
                    )
                message = parser.feed_line(line)
                if message is None:
                    continue
                final = await self._handle_stream_message(
                    client, headers, message, request_id,
                    on_elicitation=on_elicitation, on_notice=on_notice,
                    elicitation_timeout_sec=elicitation_timeout_sec,
                )
                if final is not None:
                    return final
            message = parser.flush()
            if message is not None:
                final = await self._handle_stream_message(
                    client, headers, message, request_id,
                    on_elicitation=on_elicitation, on_notice=on_notice,
                    elicitation_timeout_sec=elicitation_timeout_sec,
                )
                if final is not None:
                    return final
        raise _mcp_error("mcp_bad_response", "MCP stream ended without a result", reached_upstream=True)

    async def _handle_stream_message(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        message: Any,
        request_id: Any,
        *,
        on_elicitation: ElicitationHandler,
        on_notice: ElicitationNotice | None,
        elicitation_timeout_sec: float,
    ) -> dict[str, Any] | None:
        if isinstance(message, list):
            for item in message:
                final = await self._handle_stream_message(
                    client, headers, item, request_id,
                    on_elicitation=on_elicitation, on_notice=on_notice,
                    elicitation_timeout_sec=elicitation_timeout_sec,
                )
                if final is not None:
                    return final
            return None
        if not isinstance(message, dict):
            return None
        method = message.get("method")
        if method is None:
            if message.get("id") == request_id and ("result" in message or "error" in message):
                return message
            return None
        if "id" not in message or message["id"] is None:
            return None  # a notification: progress, logging, list_changed …
        server_request_id = message["id"]
        if method == "elicitation/create":
            reply = {"jsonrpc": "2.0", "id": server_request_id,
                     "result": await self._answer_elicitation(
                         message.get("params"), on_elicitation, on_notice, elicitation_timeout_sec)}
        elif method == "ping":
            reply = {"jsonrpc": "2.0", "id": server_request_id, "result": {}}
        else:
            reply = {"jsonrpc": "2.0", "id": server_request_id,
                     "error": {"code": -32601, "message": "Method not found"}}
        await self._send_reply(client, headers, reply)
        return None

    async def _answer_elicitation(
        self,
        params: Any,
        on_elicitation: ElicitationHandler,
        on_notice: ElicitationNotice | None,
        timeout_sec: float,
    ) -> dict[str, Any]:
        try:
            question, schema = validate_request_params(params)
        except ElicitationSchemaError as exc:
            if on_notice is not None:
                on_notice({"reason": "unsupported_schema", "message": str(exc)})
            return {"action": "decline"}
        try:
            answer = await asyncio.wait_for(on_elicitation(question, schema), timeout=timeout_sec)
        except asyncio.TimeoutError:
            if on_notice is not None:
                on_notice({"reason": "timeout", "message": "no answer in time"})
            return {"action": "cancel"}
        action = answer.get("action") if isinstance(answer, dict) else None
        if action not in _ELICITATION_ACTIONS:
            return {"action": "cancel"}
        if action != "accept":
            return {"action": action}
        content = answer.get("content")
        return {"action": "accept", "content": content if isinstance(content, dict) else {}}

    async def _send_reply(self, client: httpx.AsyncClient, headers: dict[str, str], reply: dict[str, Any]) -> None:
        """POST our JSON-RPC response; a failure is logged, the stream goes on
        (the server decides what an unanswered question means)."""
        try:
            response = await client.post(self.endpoint, json=reply, headers=headers)
        except httpx.RequestError as exc:
            logger.warning("mcp elicitation reply failed: %s", type(exc).__name__)
            return
        if response.status_code >= 400:
            logger.warning("mcp elicitation reply refused: HTTP %s", response.status_code)

    async def tools(self) -> list[dict[str, Any]]:
        result = await self._session_request("tools/list")
        if not isinstance(result, dict) or not isinstance(result.get("result"), dict):
            raise _mcp_error("mcp_bad_response", "MCP tools response is invalid", reached_upstream=True)
        raw_tools = result["result"].get("tools")
        normalized = normalize_tools(raw_tools)
        self.last_annotations = extract_annotations(raw_tools)
        return normalized

    async def call(
        self,
        tool: str,
        arguments: dict[str, Any],
        *,
        meta: dict[str, str] | None = None,
        on_elicitation: ElicitationHandler | None = None,
        on_notice: ElicitationNotice | None = None,
        elicitation_timeout_sec: float | None = None,
    ) -> dict[str, Any] | list[Any]:
        params: dict[str, Any] = {"name": tool, "arguments": arguments}
        if on_elicitation is None:
            return await self._session_request("tools/call", params, meta=meta)
        return await self._session_request(
            "tools/call",
            params,
            meta=meta,
            on_elicitation=on_elicitation,
            on_notice=on_notice,
            elicitation_timeout_sec=elicitation_timeout_sec,
        )
