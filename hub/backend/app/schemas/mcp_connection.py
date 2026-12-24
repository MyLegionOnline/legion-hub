"""Safe status DTOs for HTTP MCP connection verification."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class McpToolSnapshotOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    inputSchema: dict[str, Any] = Field(default_factory=dict)


class McpSafeErrorOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    remedy: str
    retryable: bool = True
    details: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str | None = None


class McpConnectionStatusOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    installed_item_id: UUID
    status: Literal["unknown", "checking", "verified", "error", "expired"]
    available: bool = False
    ready_for_room: bool = False
    tools: list[McpToolSnapshotOut] = Field(default_factory=list)
    tool_count: int = 0
    # ``tools_count`` is retained as a descriptive alias for clients that use
    # the wording from the room status contract.
    tools_count: int = 0
    tool_fingerprint: str | None = None
    # MCP annotation hints per tool name, outside ``tools`` (access modes R4).
    tool_annotations: dict[str, dict[str, bool]] = Field(default_factory=dict)
    checked_at: datetime | None = None
    expires_at: datetime | None = None
    ttl_seconds: int = 0
    last_error_code: str | None = None
    last_error: McpSafeErrorOut | None = None
    latency_ms: int | None = None
    correlation_id: str | None = None


class McpRoomBindingOut(BaseModel):
    room_id: UUID
    available: bool
    status: Literal["available", "unavailable"]


class McpAgentScopeOut(BaseModel):
    """Which agents of a room get one room MCP server's tools.

    internal design notes §3.5. ``all`` → every agent
    of the room (``agent_ids`` is empty); ``selected`` → only ``agent_ids``
    (empty means nobody).
    """

    mode: Literal["all", "selected"] = "all"
    agent_ids: list[UUID] = Field(default_factory=list)


class McpAccessModeOut(BaseModel):
    """Access mode of one room MCP server (internal design notes R1).

    ``ask`` → the server's own questions go to the person; ``confirm`` → risky
    tools need approval before the call; ``trusted`` → questions are
    auto-accepted and audited. No stored row is ``ask``.
    """

    mode: Literal["ask", "confirm", "trusted"] = "ask"


class McpAccessModeIn(BaseModel):
    mode: Literal["ask", "confirm", "trusted"]


class McpAgentScopeIn(BaseModel):
    mode: Literal["all", "selected"]
    agent_ids: list[UUID] = Field(default_factory=list, max_length=200)


__all__ = [
    "McpAccessModeIn",
    "McpAccessModeOut",
    "McpAgentScopeIn",
    "McpAgentScopeOut",
    "McpConnectionStatusOut",
    "McpRoomBindingOut",
    "McpSafeErrorOut",
    "McpToolSnapshotOut",
]
