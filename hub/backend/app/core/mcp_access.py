"""Room MCP server access modes and MCP elicitation rules.

internal design notes. Pure functions only: no DB, no
I/O. The gateway relays a server's ``elicitation/create`` request; the Hub
decides what to answer from the server's access mode in the room:

* ``ask`` (default) — no Hub gate before a call; every question the server
  asks goes to the person as a card.
* ``confirm`` — a risky tool (R3) needs approval before the call: ChatMaster
  in a proxy session (R6), otherwise the person. A pure yes/no question the
  server asks inside an approved call is covered by that approval.
* ``trusted`` — no gate; questions are auto-accepted (R5) and audited.

The VPS policy (``core.mcp_policy``, ``Room.vps_access_mode``) is separate
and untouched.
"""

from __future__ import annotations

import enum
from typing import Any


class McpAccessMode(str, enum.Enum):
    ask = "ask"
    confirm = "confirm"
    trusted = "trusted"


DEFAULT_MODE = McpAccessMode.ask

#: Spec limits we enforce on ``requestedSchema`` (MCP 2025-06-18 / 2025-11-25
#: "form" mode: a flat object of primitive properties).
MAX_SCHEMA_PROPERTIES = 20
MAX_MESSAGE_CHARS = 4000
_PRIMITIVE_TYPES = frozenset({"string", "number", "integer", "boolean"})


def parse_mode(value: Any) -> McpAccessMode:
    """Stored/requested value → mode; anything unknown falls back to ``ask``."""
    if isinstance(value, McpAccessMode):
        return value
    try:
        return McpAccessMode(str(value))
    except ValueError:
        return DEFAULT_MODE


def is_risky_tool(annotations: Any) -> bool:
    """R3: risky = ``destructiveHint: true`` or not declared ``readOnlyHint: true``.

    A server without annotations makes every tool risky (fail closed).
    Annotations are hints from an untrusted server: this guards against the
    agent's mistakes, not against a hostile server.
    """
    if not isinstance(annotations, dict):
        return True
    if annotations.get("destructiveHint") is True:
        return True
    return annotations.get("readOnlyHint") is not True


#: MCP tool annotation hints kept by the Hub (R3/R4); booleans only.
ANNOTATION_HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
MAX_ANNOTATED_TOOLS = 512


def sanitize_tool_annotations(raw: Any, names: Any = None) -> dict[str, dict[str, bool]]:
    """``{tool: {hint: bool}}`` from untrusted input (gateway body or stored JSON).

    Keeps only the known boolean hints, string tool names and — when *names*
    is given — tools that are in the listing. Never raises. Kept outside the
    tool list so a changed hint does not change the tool fingerprint (R4).
    """
    out: dict[str, dict[str, bool]] = {}
    if not isinstance(raw, dict):
        return out
    allowed = set(names) if names is not None else None
    for name, hints in raw.items():
        if len(out) >= MAX_ANNOTATED_TOOLS:
            break
        if not isinstance(name, str) or not name or len(name) > 255 or not isinstance(hints, dict):
            continue
        if allowed is not None and name not in allowed:
            continue
        clean = {key: hints[key] for key in ANNOTATION_HINTS if isinstance(hints.get(key), bool)}
        if clean:
            out[name] = clean
    return out


class ElicitationSchemaError(ValueError):
    """``requestedSchema`` outside what a form card can render."""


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
        # 2025-11-25 multi-select: {"type": "array", "items": {"enum": [...]}}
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


def validate_requested_schema(schema: Any) -> dict[str, Any]:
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


def is_pure_confirmation(schema: Any) -> bool:
    """A yes/no question: no fields, or only boolean fields (R3 coverage in ``confirm``)."""
    try:
        kinds = validate_requested_schema(schema)
    except ElicitationSchemaError:
        return False
    return all(kind == "boolean" for kind in kinds.values())


def auto_accept_content(schema: Any) -> dict[str, Any] | None:
    """R5: the ``content`` of an automatic ``accept``, or ``None`` when a person must answer.

    Fields take their ``default``; a boolean without a default becomes
    ``true``; an optional field without a default is left out. A required
    non-boolean field without a default is a value only the person can give
    (a position size, a ticker), so the question goes to them.
    """
    try:
        kinds = validate_requested_schema(schema)
    except ElicitationSchemaError:
        return None
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    content: dict[str, Any] = {}
    for name, kind in kinds.items():
        prop = properties[name]
        if "default" in prop:
            content[name] = prop["default"]
        elif kind == "boolean":
            content[name] = True
        elif name in required:
            return None
    return content


ANSWER_ACTIONS = ("accept", "decline", "cancel")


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


def validate_answer_content(schema: Any, content: Any) -> dict[str, Any]:
    """The person's ``accept`` form answer, checked against ``requestedSchema``.

    Same rules as the Gateway's ``validate_answer`` (E1), so a bad answer is
    refused at the card (the question stays open) instead of being turned into
    a ``422`` by the Gateway after the card has closed.
    """
    kinds = validate_requested_schema(schema)
    properties = schema.get("properties") or {}
    content = content or {}
    if not isinstance(content, dict):
        raise ElicitationSchemaError("content must be an object")
    for name, value in content.items():
        if name not in kinds:
            raise ElicitationSchemaError(f"unknown field: {name}")
        if not _value_fits(kinds[name], properties[name], value):
            raise ElicitationSchemaError(f"field {name} does not match its type")
    missing = [name for name in schema.get("required") or [] if name not in content]
    if missing:
        raise ElicitationSchemaError(f"missing required field: {missing[0]}")
    return content


AUDIT_STRING_CHARS = 200


def summarize_answer(content: Any) -> dict[str, Any]:
    """Bounded copy of a form answer for the room history: long strings are cut."""
    if not isinstance(content, dict):
        return {}
    out: dict[str, Any] = {}
    for name, value in list(content.items())[:MAX_SCHEMA_PROPERTIES]:
        if isinstance(value, str) and len(value) > AUDIT_STRING_CHARS:
            value = value[:AUDIT_STRING_CHARS] + "…"
        elif isinstance(value, list):
            value = [str(choice)[:AUDIT_STRING_CHARS] for choice in value[:MAX_SCHEMA_PROPERTIES]]
        out[str(name)[:100]] = value
    return out


# --- texts returned to the agent (English; the agent's language) ----------

def agent_declined_text(tool: str, server: str, *, decided_by: str) -> str:
    return (
        f"Error: [mcp_declined] {decided_by} declined '{tool}' on MCP server '{server}'. "
        "Do not retry the same call. Report what you were about to do and why; "
        "if it has to run without a question each time, the room owner can switch "
        "this server's access mode to Confirm or Trusted (Room → MCP servers)."
    )


def agent_unanswered_text(tool: str, server: str) -> str:
    return (
        f"Error: [mcp_unanswered] nobody answered the confirmation for '{tool}' on MCP server "
        f"'{server}' in time, so it did not run. Do not retry in a loop: finish what you can "
        "without it and say that this step waits for the person's confirmation."
    )


def agent_bad_question_text(tool: str, server: str) -> str:
    return (
        f"Error: [mcp_elicitation_unsupported] MCP server '{server}' asked a question for "
        f"'{tool}' that the Hub cannot show as a form, so it was declined. Report this to the "
        "person; the server's question format needs to be simplified."
    )


# --- system-prompt hint (E6) ---------------------------------------------------

_PROMPT_HINT = (
    "[MCP access]\n"
    "A call to an MCP server tool may wait for a confirmation (from the person or the "
    "room's ChatMaster) or for an answer to a question the server asks; the call returns "
    "once it is answered. Call the tool directly: do not ask the person for permission in "
    "the chat first. If the result is "
    "[mcp_declined] or [mcp_unanswered], the tool did not run: do not retry the same call; "
    "say what you were about to do and go on with the rest."
)


def prompt_hint() -> str:
    """System-prompt lines about access confirmations and server questions (E6)."""
    return _PROMPT_HINT
