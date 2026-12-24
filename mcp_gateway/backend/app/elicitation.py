"""MCP elicitation: a server's question to the person in the middle of a call.

internal design notes E1. The Gateway only relays: it
declares form elicitation to the upstream server, reads the call's SSE stream,
hands every ``elicitation/create`` to the Hub as an NDJSON frame and sends the
Hub's answer back to the server in the same MCP session. What to answer
(ask the person, ChatMaster, auto-accept) is the Hub's decision (E3).

Pure helpers plus the in-process registry of questions waiting for an answer.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

#: Spec limits on a form ``requestedSchema`` (MCP 2025-06-18 / 2025-11-25:
#: a flat object of primitive properties). Mirrors hub ``app.core.mcp_access``.
MAX_SCHEMA_PROPERTIES = 20
MAX_MESSAGE_CHARS = 4000
#: The protocol version a call that can be asked questions is initialised with
#: (form/url elicitation modes). Discovery keeps the older version.
ELICITATION_PROTOCOL_VERSION = "2025-11-25"
#: ``{"form": {}}`` is understood by 2025-11-25 and, as "the key is present",
#: by 2025-06-18. The ``url`` mode is not declared (plan O3).
ELICITATION_CAPABILITIES: dict[str, Any] = {"elicitation": {"form": {}}}
ACTIONS = frozenset({"accept", "decline", "cancel"})
_PRIMITIVE_TYPES = frozenset({"string", "number", "integer", "boolean"})


class ElicitationSchemaError(ValueError):
    """``requestedSchema`` outside what a form can render."""


class ElicitationAnswerError(ValueError):
    """An answer whose ``content`` does not fit the question's schema."""


def _property_kind(prop: Any) -> str:
    if not isinstance(prop, dict):
        raise ElicitationSchemaError("property must be an object")
    if "oneOf" in prop or "anyOf" in prop:
        options = prop.get("oneOf") or prop.get("anyOf")
        if not isinstance(options, list) or not options:
            raise ElicitationSchemaError("enum options must be a non-empty list")
        for option in options:
            if not isinstance(option, dict) or "const" not in option:
                raise ElicitationSchemaError("enum options must carry const")
        return "enum"
    if prop.get("type") == "array":
        items = prop.get("items")
        if not isinstance(items, dict) or not isinstance(items.get("enum") or items.get("anyOf"), list):
            raise ElicitationSchemaError("array properties must be a multi-select enum")
        return "multi_enum"
    kind = prop.get("type")
    if kind not in _PRIMITIVE_TYPES:
        raise ElicitationSchemaError(f"unsupported property type: {kind!r}")
    if kind == "string" and "enum" in prop:
        if not isinstance(prop["enum"], list) or not prop["enum"]:
            raise ElicitationSchemaError("enum must be a non-empty list")
        return "enum"
    return kind


def validate_requested_schema(schema: Any) -> dict[str, str]:
    """Check a form ``requestedSchema``; return ``{name: kind}`` of its properties."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ElicitationSchemaError("requestedSchema must be an object schema")
    properties = schema.get("properties") or {}
    if not isinstance(properties, dict):
        raise ElicitationSchemaError("properties must be an object")
    if len(properties) > MAX_SCHEMA_PROPERTIES:
        raise ElicitationSchemaError("too many properties")
    required = schema.get("required") or []
    if not isinstance(required, list) or any(name not in properties for name in required):
        raise ElicitationSchemaError("required lists an unknown property")
    return {str(name): _property_kind(prop) for name, prop in properties.items()}


def validate_request_params(params: Any) -> tuple[str, dict[str, Any]]:
    """``elicitation/create`` params → ``(message, requestedSchema)`` or ``ElicitationSchemaError``."""
    if not isinstance(params, dict):
        raise ElicitationSchemaError("params must be an object")
    mode = params.get("mode", "form")
    if mode != "form":
        raise ElicitationSchemaError(f"unsupported elicitation mode: {mode!r}")
    message = params.get("message")
    if not isinstance(message, str) or not message.strip():
        raise ElicitationSchemaError("message must be a non-empty string")
    if len(message) > MAX_MESSAGE_CHARS:
        raise ElicitationSchemaError("message is too long")
    schema = params.get("requestedSchema")
    if schema is None:
        schema = {"type": "object", "properties": {}}
    validate_requested_schema(schema)
    return message, schema


def _value_fits(kind: str, prop: dict[str, Any], value: Any) -> bool:
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "string":
        return isinstance(value, str)
    if kind == "enum":
        options = prop.get("enum")
        if options is None:
            options = [option.get("const") for option in (prop.get("oneOf") or prop.get("anyOf") or [])]
        return value in options
    if kind == "multi_enum":
        items = prop.get("items") or {}
        options = items.get("enum")
        if options is None:
            options = [option.get("const") for option in (items.get("anyOf") or [])]
        return isinstance(value, list) and all(choice in options for choice in value)
    return False


def validate_answer(schema: dict[str, Any], action: str, content: Any) -> dict[str, Any] | None:
    """Check the Hub's answer; return the ``result`` to send the server."""
    if action not in ACTIONS:
        raise ElicitationAnswerError("action must be accept, decline or cancel")
    if action != "accept":
        return {"action": action}
    content = content or {}
    if not isinstance(content, dict):
        raise ElicitationAnswerError("content must be an object")
    kinds = validate_requested_schema(schema)
    properties = schema.get("properties") or {}
    for name, value in content.items():
        if name not in kinds:
            raise ElicitationAnswerError(f"unknown field: {name}")
        if not _value_fits(kinds[name], properties[name], value):
            raise ElicitationAnswerError(f"field {name} does not match its type")
    missing = [name for name in schema.get("required") or [] if name not in content]
    if missing:
        raise ElicitationAnswerError(f"missing required field: {missing[0]}")
    return {"action": "accept", "content": content}


class SseParser:
    """Incremental ``text/event-stream`` → JSON messages (one per event).

    Multi-line ``data:`` fields are joined with ``\\n`` as the SSE spec says;
    events without data and comments are skipped; a non-JSON event is skipped.
    """

    def __init__(self) -> None:
        self._data: list[str] = []

    def feed_line(self, line: str) -> Any | None:
        line = line.rstrip("\r")
        if line == "":
            if not self._data:
                return None
            raw = "\n".join(self._data)
            self._data = []
            try:
                return json.loads(raw)
            except ValueError:
                return None
        if line.startswith(":"):
            return None
        name, _, value = line.partition(":")
        if name == "data":
            self._data.append(value[1:] if value.startswith(" ") else value)
        return None

    def flush(self) -> Any | None:
        return self.feed_line("")


@dataclass
class PendingElicitation:
    """A question waiting for the Hub's answer to ``/elicitations/{id}``."""

    call_id: str
    elicitation_id: str
    user_id: str
    schema: dict[str, Any]
    future: asyncio.Future = field(repr=False)
    created_at: float = field(default_factory=time.monotonic)


class ElicitationRegistry:
    """In-process: the Gateway runs as one replica; the answer must reach the
    process that holds the call's open SSE stream."""

    def __init__(self) -> None:
        self._pending: dict[tuple[str, str], PendingElicitation] = {}

    def open(self, *, call_id: str, elicitation_id: str, user_id: str, schema: dict[str, Any]) -> PendingElicitation:
        pending = PendingElicitation(
            call_id=call_id,
            elicitation_id=elicitation_id,
            user_id=user_id,
            schema=schema,
            future=asyncio.get_running_loop().create_future(),
        )
        self._pending[(call_id, elicitation_id)] = pending
        return pending

    def get(self, call_id: str, elicitation_id: str) -> PendingElicitation | None:
        return self._pending.get((call_id, elicitation_id))

    def close(self, call_id: str, elicitation_id: str) -> None:
        self._pending.pop((call_id, elicitation_id), None)

    def __len__(self) -> int:
        return len(self._pending)


registry = ElicitationRegistry()
