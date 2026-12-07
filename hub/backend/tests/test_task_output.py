"""Task.output checked against Task.output_schema (internal design notes E2).

Covers:
  1. validate_output / OutputGate — valid, invalid, too large, missing,
     JSON-string output, two rejections then failure, settle.
  2. close_session schema — ``output`` only for a task with a schema;
     filter_by_kind keeps it on the agent side only.
  3. Prompt — the Task Data block carries "Required output" only with a schema;
     the close note shows the output to the reviewer.
  4. Both proxy tool loops (Anthropic, OpenAI): an invalid output is handed back
     as a tool error and the session stays open; a valid one closes it; a task
     without a schema closes exactly as before.
"""
from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.task_output import (
    MAX_OUTPUT_BYTES,
    MAX_OUTPUT_REJECTIONS,
    OutputGate,
    gate_for_task,
    output_preview,
    validate_output,
)

SCHEMA = {
    "type": "object",
    "required": ["topics"],
    "properties": {"topics": {"type": "array", "items": {"type": "string"}}},
}
GOOD = {"topics": ["rust", "go"]}
BAD = {"topics": [1, 2]}


# ---------------------------------------------------------------------------
# 1. Validation
# ---------------------------------------------------------------------------


class TestValidateOutput:
    def test_valid(self):
        assert validate_output(SCHEMA, GOOD) is None

    def test_invalid_names_the_path(self):
        err = validate_output(SCHEMA, BAD)
        assert err is not None
        assert "output.topics[0]" in err
        assert "is not of type 'string'" in err

    def test_missing_required_field(self):
        err = validate_output(SCHEMA, {})
        assert "'topics' is a required property" in err

    def test_missing_output(self):
        assert "output is missing" in validate_output(SCHEMA, None)

    def test_too_large(self):
        big = {"topics": ["x" * (MAX_OUTPUT_BYTES + 1)]}
        err = validate_output(SCHEMA, big)
        assert "limit is 65,536" in err
        assert "workspace file" in err

    def test_broken_schema_is_not_the_agents_fault(self):
        assert validate_output({"type": "no-such-type"}, {"a": 1}) is None


class TestOutputGate:
    def test_valid_close_passes(self):
        gate = OutputGate(schema=SCHEMA)
        assert gate.check({"summary": "done", "output": GOOD}) is None
        assert gate.output == GOOD
        assert gate.settle({"output": GOOD}) is None

    def test_json_string_output_is_accepted(self):
        gate = OutputGate(schema=SCHEMA)
        assert gate.check({"output": json.dumps(GOOD)}) is None
        assert gate.output == GOOD

    def test_two_rejections_then_the_close_goes_through_failed(self):
        gate = OutputGate(schema=SCHEMA)
        first = gate.check({"output": BAD})
        assert first.startswith("close_session rejected")
        assert "1 more rejection allowed" in first
        second = gate.check({"output": BAD})
        assert "the next invalid output fails the task" in second
        assert gate.rejections == MAX_OUTPUT_REJECTIONS
        # Third invalid close: let it through, the caller fails the task.
        assert gate.check({"output": BAD}) is None
        assert gate.failed
        assert "output.topics[0]" in gate.settle({"output": BAD})

    def test_a_fixed_output_after_a_rejection_passes(self):
        gate = OutputGate(schema=SCHEMA)
        assert gate.check({"output": BAD}) is not None
        assert gate.check({"output": GOOD}) is None
        assert gate.settle({"output": GOOD}) is None
        assert not gate.failed

    def test_settle_catches_a_close_that_skipped_check(self):
        # A forced close never passes through check().
        gate = OutputGate(schema=SCHEMA)
        assert "output is missing" in gate.settle({"summary": "forced"})

    def test_no_schema_no_gate(self):
        assert gate_for_task(MagicMock(output_schema=None)) is None
        assert gate_for_task(MagicMock(output_schema={})) is None
        assert gate_for_task(MagicMock(output_schema=SCHEMA)).schema == SCHEMA

    def test_preview_is_capped(self):
        text = output_preview({"a": "x" * 5000})
        assert len(text) < 2100
        assert "chars]" in text


# ---------------------------------------------------------------------------
# 2. close_session schema and kind filter
# ---------------------------------------------------------------------------


class TestCloseTool:
    def test_output_only_with_a_schema(self):
        from app.core.proxy_session import close_tools_for_role

        ant, oai = close_tools_for_role("agent")
        assert "output" not in ant["input_schema"]["properties"]
        assert "output" not in oai["function"]["parameters"]["properties"]

        ant, oai = close_tools_for_role("agent", with_output=True)
        assert "output" in ant["input_schema"]["properties"]
        assert ant["input_schema"]["required"] == ["output"]
        assert oai["function"]["parameters"]["required"] == ["output"]

    def test_chat_master_never_gets_output(self):
        from app.core.proxy_session import close_tools_for_role

        ant, _ = close_tools_for_role("chat_master", with_output=True)
        assert "output" not in ant["input_schema"]["properties"]

    def test_full_schema_has_no_output(self):
        from app.core.session_close import ANTHROPIC_CLOSE_TOOL

        assert "output" not in ANTHROPIC_CLOSE_TOOL["input_schema"]["properties"]

    def test_filter_by_kind(self):
        from app.core.session_close import SessionCloseActions, filter_by_kind

        actions = SessionCloseActions.model_validate({"summary": "s", "output": GOOD})
        agent = MagicMock(kind="cm_agent_proxy", side="agent")
        kept, dropped = filter_by_kind(actions, agent)
        assert kept.output == GOOD and dropped == []

        cm = MagicMock(kind="cm_agent_proxy", side="chat_master")
        kept, dropped = filter_by_kind(actions, cm)
        assert kept.output is None and dropped == ["output"]


# ---------------------------------------------------------------------------
# 3. Prompt and close note
# ---------------------------------------------------------------------------


def _task_dict(schema=None) -> dict:
    return {
        "id": "t1", "title": "Collect topics", "description": "d", "state": "in_progress",
        "assigned_agent_id": None, "goal_id": None, "updated_at": "now",
        "output_schema": schema,
    }


class TestPrompt:
    def test_required_output_block(self):
        from app.core.memory_layer import _render_task_data

        text = _render_task_data(_task_dict(SCHEMA))
        assert "## Required output" in text
        assert '"required": [' in text

    def test_no_block_without_schema(self):
        from app.core.memory_layer import _render_task_data

        assert "Required output" not in _render_task_data(_task_dict())

    def test_close_note_shows_output(self):
        from app.core.proxy_session import _render_close_note
        from app.core.session_close import SessionCloseActions

        note = _render_close_note(SessionCloseActions(summary="done", output=GOOD))
        assert "Output (passed the task's schema)" in note
        assert '"rust"' in note
        assert "Output" not in _render_close_note(SessionCloseActions(summary="done"))


# ---------------------------------------------------------------------------
# 4. Tool loops
# ---------------------------------------------------------------------------


def _make_db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.scalars.return_value.first.return_value = None
    result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=result)
    return db


def _anthropic_client(*payloads: dict) -> tuple[MagicMock, MagicMock]:
    def _resp(payload):
        resp = MagicMock()
        resp.status_code = 200
        resp.text = ""
        resp.raise_for_status = MagicMock()
        resp.json.return_value = payload
        return resp

    client = MagicMock()
    client.post = AsyncMock(side_effect=[_resp(p) for p in payloads])
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx, client


def _ant_close(call_id: str, close_input: dict) -> dict:
    return {
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "stop_reason": "tool_use",
        "content": [
            {"type": "tool_use", "id": call_id, "name": "close_session", "input": close_input},
        ],
    }


def _oai_close(call_id: str, close_input: dict) -> MagicMock:
    tc = MagicMock()
    tc.id = call_id
    tc.function.name = "close_session"
    tc.function.arguments = json.dumps(close_input)
    message = MagicMock()
    message.content = None
    message.tool_calls = [tc]
    message.reasoning = None
    message.reasoning_content = None
    message.reasoning_details = None
    choice = MagicMock()
    choice.message = message
    choice.finish_reason = "tool_calls"
    resp = MagicMock()
    resp.choices = [choice]
    resp.usage = MagicMock(prompt_tokens=10, completion_tokens=5)
    resp.usage.completion_tokens_details = None
    return resp


async def _run_anthropic(gate, *payloads):
    from app.core.proxy_session import _call_llm_with_tools

    ctx, client = _anthropic_client(*payloads)
    with (
        patch("app.core.proxy_session.httpx.AsyncClient", return_value=ctx),
        patch("app.core.proxy_session.emit_event", new_callable=AsyncMock),
        patch("app.core.proxy_session.emit_status", new_callable=AsyncMock),
        patch("app.core.proxy_session.emit_interim_text_event", new_callable=AsyncMock),
    ):
        result = await _call_llm_with_tools(
            {"provider": "anthropic", "model": "m", "api_key": "k"},
            "SYS",
            [{"role": "user", "content": "hi"}],
            room_id=uuid.uuid4(),
            session_id=uuid.uuid4(),
            task_id=None,
            db=_make_db(),
            context_role="agent",
            output_gate=gate,
        )
    return result, client


class TestAnthropicLoop:
    @pytest.mark.asyncio
    async def test_invalid_output_goes_back_then_valid_closes(self):
        gate = OutputGate(schema=SCHEMA)
        (text, close, *_), client = await _run_anthropic(
            gate,
            _ant_close("c1", {"summary": "s", "output": BAD}),
            _ant_close("c2", {"summary": "s", "output": GOOD}),
        )
        assert text is None
        assert close["output"] == GOOD
        assert client.post.await_count == 2
        first_body = client.post.await_args_list[0].kwargs["json"]
        close_tool = next(t for t in first_body["tools"] if t["name"] == "close_session")
        assert close_tool["input_schema"]["required"] == ["output"]
        second_body = client.post.await_args_list[1].kwargs["json"]
        results = [
            block
            for msg in second_body["messages"]
            if isinstance(msg.get("content"), list)
            for block in msg["content"]
            if block.get("type") == "tool_result"
        ]
        assert results[-1]["is_error"] is True
        assert "output.topics[0]" in results[-1]["content"]

    @pytest.mark.asyncio
    async def test_third_invalid_close_goes_through_with_the_gate_failed(self):
        gate = OutputGate(schema=SCHEMA)
        (_, close, *_), client = await _run_anthropic(
            gate,
            _ant_close("c1", {"output": BAD}),
            _ant_close("c2", {"output": BAD}),
            _ant_close("c3", {"output": BAD}),
        )
        assert close == {"output": BAD}
        assert gate.failed
        assert gate.settle(close) is not None

    @pytest.mark.asyncio
    async def test_without_schema_close_is_unchanged(self):
        (_, close, *_), client = await _run_anthropic(
            None, _ant_close("c1", {"summary": "done"})
        )
        assert close == {"summary": "done"}
        body = client.post.await_args_list[0].kwargs["json"]
        close_tool = next(t for t in body["tools"] if t["name"] == "close_session")
        assert "output" not in close_tool["input_schema"]["properties"]


class TestOpenAILoop:
    @pytest.mark.asyncio
    async def test_invalid_output_goes_back_then_valid_closes(self):
        from app.core.proxy_session import _call_llm_with_tools

        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=[
            _oai_close("c1", {"output": BAD}),
            _oai_close("c2", {"output": GOOD}),
        ])
        gate = OutputGate(schema=SCHEMA)
        with (
            patch("app.core.proxy_session.AsyncOpenAI", return_value=client),
            patch("app.core.proxy_session.emit_event", new_callable=AsyncMock),
            patch("app.core.proxy_session.emit_status", new_callable=AsyncMock),
            patch("app.core.proxy_session.emit_interim_text_event", new_callable=AsyncMock),
        ):
            text, close, *_ = await _call_llm_with_tools(
                {"provider": "openai", "model": "m", "api_key": "k"},
                "SYS",
                [{"role": "user", "content": "hi"}],
                room_id=uuid.uuid4(),
                session_id=uuid.uuid4(),
                task_id=None,
                db=_make_db(),
                context_role="agent",
                output_gate=gate,
            )
        assert close["output"] == GOOD
        calls = client.chat.completions.create.await_args_list
        assert len(calls) == 2
        tools = calls[0].kwargs["tools"]
        close_tool = next(t for t in tools if t["function"]["name"] == "close_session")
        assert close_tool["function"]["parameters"]["required"] == ["output"]
        tool_msgs = [m for m in calls[1].kwargs["messages"] if m.get("role") == "tool"]
        assert "close_session rejected" in tool_msgs[-1]["content"]
