"""internal design notes — E0 contract of core.mcp_access."""

import pytest

from app.core import mcp_access as ma
from app.models import RoomMcpAccess


def test_parse_mode_defaults_to_ask():
    assert ma.parse_mode(None) is ma.McpAccessMode.ask
    assert ma.parse_mode("bogus") is ma.McpAccessMode.ask
    assert ma.parse_mode("confirm") is ma.McpAccessMode.confirm
    assert ma.parse_mode(ma.McpAccessMode.trusted) is ma.McpAccessMode.trusted


def test_model_defaults_and_constraint():
    row = RoomMcpAccess.__table__
    assert row.name == "room_mcp_access"
    assert {c.name for c in row.primary_key.columns} == {"room_id", "user_installed_item_id"}
    assert row.c.mode.server_default.arg == "ask"
    checks = [c for c in row.constraints if getattr(c, "name", None) == "ck_room_mcp_access_mode"]
    assert checks and "'trusted'" in str(checks[0].sqltext)


@pytest.mark.parametrize(
    "annotations,risky",
    [
        (None, True),
        ({}, True),
        ({"readOnlyHint": True}, False),
        ({"readOnlyHint": False}, True),
        ({"readOnlyHint": True, "destructiveHint": True}, True),
        ({"destructiveHint": False}, True),
        ({"readOnlyHint": "true"}, True),
    ],
)
def test_is_risky_tool(annotations, risky):
    assert ma.is_risky_tool(annotations) is risky


CONFIRM = {
    "type": "object",
    "properties": {"confirm": {"type": "boolean", "description": "Set leverage to 10x?"}},
    "required": ["confirm"],
}


def test_pure_confirmation():
    assert ma.is_pure_confirmation(CONFIRM)
    assert ma.is_pure_confirmation({"type": "object", "properties": {}})
    assert not ma.is_pure_confirmation(
        {"type": "object", "properties": {"size": {"type": "number"}}}
    )
    assert not ma.is_pure_confirmation({"type": "array"})


def test_auto_accept_fills_booleans_and_defaults():
    schema = {
        "type": "object",
        "properties": {
            "confirm": {"type": "boolean"},
            "mode": {"type": "string", "enum": ["cross", "isolated"], "default": "isolated"},
            "note": {"type": "string"},
        },
        "required": ["confirm", "mode"],
    }
    assert ma.auto_accept_content(schema) == {"confirm": True, "mode": "isolated"}


def test_auto_accept_keeps_explicit_false_default():
    schema = {"type": "object", "properties": {"dry_run": {"type": "boolean", "default": False}}}
    assert ma.auto_accept_content(schema) == {"dry_run": False}


def test_auto_accept_refuses_required_value_without_default():
    schema = {
        "type": "object",
        "properties": {"size": {"type": "number"}},
        "required": ["size"],
    }
    assert ma.auto_accept_content(schema) is None


@pytest.mark.parametrize(
    "schema",
    [
        None,
        {"type": "object", "properties": {"x": {"type": "object"}}},
        {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["y"]},
        {"type": "object", "properties": {f"p{i}": {"type": "string"} for i in range(21)}},
        {"type": "object", "properties": {"x": {"type": "string", "enum": []}}},
        {"type": "object", "properties": {"x": {"oneOf": [{"title": "no const"}]}}},
    ],
)
def test_validate_rejects_unrenderable(schema):
    with pytest.raises(ma.ElicitationSchemaError):
        ma.validate_requested_schema(schema)
    assert ma.auto_accept_content(schema) is None


def test_validate_kinds():
    kinds = ma.validate_requested_schema(
        {
            "type": "object",
            "properties": {
                "a": {"type": "string"},
                "b": {"type": "integer"},
                "c": {"type": "string", "enum": ["x", "y"]},
                "d": {"oneOf": [{"const": "x", "title": "X"}]},
                "e": {"type": "array", "items": {"enum": ["x", "y"]}},
            },
        }
    )
    assert kinds == {"a": "string", "b": "integer", "c": "enum", "d": "enum", "e": "multi_enum"}


def test_agent_texts_tell_what_to_do():
    declined = ma.agent_declined_text("setLeverage", "trading-mcp", decided_by="The user")
    assert declined.startswith("Error: [mcp_declined]")
    assert "Do not retry" in declined and "Trusted" in declined
    assert "[mcp_unanswered]" in ma.agent_unanswered_text("t", "s")
    assert "[mcp_elicitation_unsupported]" in ma.agent_bad_question_text("t", "s")
