"""Structured task output checked against a schema.

internal design notes E2.  A task with ``Task.output_schema``
finishes only when the agent's ``close_session`` carries an ``output`` that
passes the schema: a node of a pipeline hands its result to the next node
through this value, not through chat or a session summary.

Tasks without a schema are untouched: no ``output`` in their close tool, no
block in their prompt, no check.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

logger = logging.getLogger(__name__)

MAX_OUTPUT_BYTES = 64 * 1024
# Rejections answered with a tool error inside one session; the next invalid
# close fails the task (stop_reason ``output_invalid``, auto-retried).
MAX_OUTPUT_REJECTIONS = 2
_MAX_ERRORS_SHOWN = 5
STOP_REASON_OUTPUT_INVALID = "output_invalid"

CLOSE_OUTPUT_PROPERTY: dict[str, Any] = {
    "type": "object",
    "description": (
        "The task's structured result. Required for this task: it must match the "
        "schema in the task's 'Required output' section. Keep it under 64 KB — put "
        "large content in a workspace file and give its path here."
    ),
}


def coerce_output(value: Any) -> Any:
    """Accept an output some models send as a JSON string instead of an object."""
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in ("{", "["):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return value
    return value


def output_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def schema_error(schema: Any) -> Optional[str]:
    """Return why *schema* is not a usable JSON Schema, or None."""
    if not isinstance(schema, dict):
        return "the output schema must be a JSON object"
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        return f"invalid output schema: {exc.message}"
    return None


def _path(err: Any) -> str:
    parts = [str(p) for p in err.absolute_path]
    return "output" + "".join(f"[{p}]" if p.isdigit() else f".{p}" for p in parts)


def validate_output(schema: dict[str, Any], output: Any) -> Optional[str]:
    """Return the validator's complaint about *output*, or None when it passes."""
    if output is None:
        return "output is missing: call close_session with an `output` field."
    size = output_size(output)
    if size > MAX_OUTPUT_BYTES:
        return (
            f"output is {size:,} bytes, the limit is {MAX_OUTPUT_BYTES:,}. "
            "Write large content to a workspace file and put its path in output."
        )
    problem = schema_error(schema)
    if problem is not None:
        # The schema came from the task, not the agent: nothing the agent can
        # fix. Accept rather than burn the session; E3's validator rejects such
        # schemas before a task is ever created.
        logger.warning("task_output: %s — output accepted unchecked", problem)
        return None
    errors = sorted(
        Draft202012Validator(schema).iter_errors(output),
        key=lambda e: list(e.absolute_path),
    )
    if not errors:
        return None
    lines = [f"- {_path(e)}: {e.message}" for e in errors[:_MAX_ERRORS_SHOWN]]
    if len(errors) > _MAX_ERRORS_SHOWN:
        lines.append(f"- … and {len(errors) - _MAX_ERRORS_SHOWN} more")
    return "output does not match the required schema:\n" + "\n".join(lines)


def render_required_output(schema: dict[str, Any]) -> str:
    """Prompt block telling the agent what ``output`` must contain."""
    return (
        "## Required output\n\n"
        "This task finishes only through close_session with an `output` field that "
        "matches this JSON Schema. It is checked by code; a mismatch is returned to "
        "you as an error to fix. Keep it under 64 KB: large content goes to a "
        "workspace file, its path goes into output.\n\n"
        "```json\n"
        f"{json.dumps(schema, ensure_ascii=False, indent=2)}\n"
        "```"
    )


@dataclass
class OutputGate:
    """Checks ``close_session`` of one agent session against the task's schema.

    ``check`` answers a close call: an error text to hand back to the agent,
    or None to let the close through.  After MAX_OUTPUT_REJECTIONS rejections
    the next invalid close goes through with ``failed`` set, and the caller
    fails the task.
    """

    schema: dict[str, Any]
    rejections: int = 0
    failed: bool = False
    last_error: Optional[str] = None
    output: Any = field(default=None)

    def check(self, close_input: dict[str, Any]) -> Optional[str]:
        output = coerce_output((close_input or {}).get("output"))
        error = validate_output(self.schema, output)
        if error is None:
            self.output = output
            self.failed = False
            self.last_error = None
            return None
        self.last_error = error
        if self.rejections >= MAX_OUTPUT_REJECTIONS:
            self.failed = True
            return None
        self.rejections += 1
        left = MAX_OUTPUT_REJECTIONS - self.rejections
        return (
            f"close_session rejected: {error}\n"
            "Fix the output and call close_session again"
            + (
                f" ({left} more rejection{'s' if left != 1 else ''} allowed before "
                "the task fails)."
                if left
                else " — the next invalid output fails the task."
            )
        )

    def settle(self, close_input: Optional[dict[str, Any]]) -> Optional[str]:
        """Final verdict on the close the loop returned: None = valid output.

        Covers closes that bypassed ``check`` (a forced close) as well as a
        gate that already gave up.
        """
        if self.failed:
            return self.last_error or "output is invalid"
        output = coerce_output((close_input or {}).get("output"))
        error = validate_output(self.schema, output)
        if error is None:
            self.output = output
        return error


def gate_for_task(task: Any) -> Optional[OutputGate]:
    schema = getattr(task, "output_schema", None)
    if not isinstance(schema, dict) or not schema:
        return None
    return OutputGate(schema=schema)


PREVIEW_MAX_CHARS = 2000


def output_preview(value: Any, limit: int = PREVIEW_MAX_CHARS) -> str:
    """Pretty JSON of an output, cut to *limit* characters for chat and review."""
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [+{len(text) - limit} chars]"
