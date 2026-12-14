"""``mcp_recheck`` — the agent's own "Check again" for the room's MCP servers.

An HTTP MCP link is offered to an agent only while its connection snapshot is
verified.  When it is not (a provider token ended early, the endpoint blinked,
a check was cut off by a restart), only the owner's "Check again" button used
to bring it back — a deferred pipeline task had nobody to press it.

This tool runs the same bounded check for the servers attached to the room and
in the agent's scope.  An OAuth link whose probe fails on authorization gets
one forced token refresh inside the check itself (``mcp_discovery``).  What it
cannot fix is reported plainly: a provider sign-in that needs the owner, or a
personal MCP runtime that is not running.  Tools that become available join the
session's tool list from the agent's next step.

The check is rate-limited per server, so an agent calling it in a loop costs at
most one probe per :data:`FORCE_COOLDOWN_SECONDS`.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Literal, Mapping, Optional
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MCP_RECHECK = "mcp_recheck"

#: A forced (cooldown-free) probe of one server at most this often per process.
FORCE_COOLDOWN_SECONDS = 30.0
_last_forced: dict[UUID, float] = {}

Fmt = Literal["anthropic", "openai"]

_DESCRIPTION = (
    "Run the connection check of the MCP servers attached to this room again — the "
    "same as the owner's 'Check again' button; a provider sign-in token is refreshed "
    "when possible. Use it when an MCP server is reported as not available or an MCP "
    "tool answers that the capability is no longer verified. Tools that pass the check "
    "join your tool list from your next step. Pass server=<name> to check one server."
)
_PARAMETERS = {
    "type": "object",
    "properties": {
        "server": {
            "type": "string",
            "description": "Name (or part of the name) of one MCP server; omit to check all unavailable ones.",
        },
    },
}


def recheck_schema(fmt: Fmt) -> dict[str, Any]:
    if fmt == "anthropic":
        return {"name": MCP_RECHECK, "description": _DESCRIPTION, "input_schema": _PARAMETERS}
    return {
        "type": "function",
        "function": {"name": MCP_RECHECK, "description": _DESCRIPTION, "parameters": _PARAMETERS},
    }


@dataclass(frozen=True)
class RecheckOutcome:
    installed_item_id: UUID
    name: str
    available: bool
    #: "ok", "verified", "cooldown", "owner_sign_in", "runtime_stopped" or an MCP error code.
    code: str
    remedy: str = ""


def _matches(name: str, server: str | None) -> bool:
    if not server:
        return True
    return server.strip().casefold() in name.casefold()


async def _room_items(
    db: AsyncSession, *, room_id: UUID, user_id: UUID, agent_id: UUID | None
) -> list[Any]:
    from app.core.mcp_gateway import agent_scope_clause
    from app.models.market import RoomMcpScope, RoomMcpServer, UserInstalledItem

    result = await db.execute(
        select(UserInstalledItem)
        .join(
            RoomMcpServer,
            and_(
                RoomMcpServer.user_installed_item_id == UserInstalledItem.id,
                RoomMcpServer.room_id == room_id,
            ),
        )
        .outerjoin(
            RoomMcpScope,
            and_(
                RoomMcpScope.user_installed_item_id == UserInstalledItem.id,
                RoomMcpScope.room_id == room_id,
            ),
        )
        .where(
            UserInstalledItem.user_id == user_id,
            UserInstalledItem.type == "mcp",
            UserInstalledItem.status == "active",
            agent_scope_clause(room_id, agent_id),
        )
        .order_by(UserInstalledItem.name, UserInstalledItem.id)
    )
    return list(result.scalars().all())


def _needs_owner_sign_in(item: Any) -> bool:
    config = item.custom_config if isinstance(getattr(item, "custom_config", None), dict) else {}
    auth = config.get("auth")
    return isinstance(auth, dict) and auth.get("mode") == "oauth" and auth.get("needs_reauth") is True


async def _check_link(db: AsyncSession, item: Any, name: str) -> RecheckOutcome:
    from app.core import mcp_discovery

    current = await mcp_discovery.mcp_connection_status(db, item)
    if current is not None and current.available:
        return RecheckOutcome(item.id, name, True, "ok")
    now = time.monotonic()
    force = now - _last_forced.get(item.id, 0.0) >= FORCE_COOLDOWN_SECONDS
    if force:
        _last_forced[item.id] = now
        status = await mcp_discovery.verify_mcp_connection(db, item, force=True)
    else:
        status = await mcp_discovery.fresh_mcp_connection_status(db, item)
    if status.available:
        return RecheckOutcome(item.id, name, True, "verified")
    code = str(status.last_error_code or ("cooldown" if not force else "mcp_unreachable"))
    if code == "mcp_oauth_required" or _needs_owner_sign_in(item):
        return RecheckOutcome(
            item.id, name, False, "owner_sign_in",
            "the provider sign-in has ended and the owner must sign in again (\"Sign in\" on the server card)",
        )
    remedy = ""
    error = getattr(status, "last_error", None)
    if error is not None:
        remedy = str(getattr(error, "remedy", "") or "")
    if not force:
        remedy = f"it was checked less than {int(FORCE_COOLDOWN_SECONDS)} s ago; try later"
    return RecheckOutcome(item.id, name, False, code, remedy)


async def _check_runtime(db: AsyncSession, item: Any, name: str) -> RecheckOutcome:
    from app.models.personal_mcp import PersonalMcpRuntime

    runtime = await db.get(PersonalMcpRuntime, item.id)
    if runtime is not None and runtime.actual_status == "verified":
        return RecheckOutcome(item.id, name, True, "ok")
    return RecheckOutcome(
        item.id, name, False, "runtime_stopped",
        "the personal MCP is not running; the owner must start it from the server card",
    )


async def recheck_room_mcp(
    db: AsyncSession,
    *,
    room_id: UUID,
    user_id: UUID,
    agent_id: UUID | None,
    server: str | None = None,
    only_ids: Optional[Iterable[UUID]] = None,
) -> list[RecheckOutcome]:
    """Check the room's MCP servers in the agent's scope again; never raises."""
    from app.core import mcp_discovery
    from app.core.mcp_gateway import _safe_mcp_display_name

    wanted = set(only_ids) if only_ids is not None else None
    outcomes: list[RecheckOutcome] = []
    try:
        items = await _room_items(db, room_id=room_id, user_id=user_id, agent_id=agent_id)
    except Exception:
        logger.warning("mcp_recheck: could not list room MCP servers room=%s", room_id, exc_info=True)
        return outcomes
    for item in items:
        if wanted is not None and item.id not in wanted:
            continue
        name = _safe_mcp_display_name(item)
        if not _matches(name, server):
            continue
        config = item.custom_config if isinstance(item.custom_config, dict) else {}
        try:
            if item.is_custom and config.get("mode") == "managed_stdio":
                outcomes.append(await _check_runtime(db, item, name))
            elif mcp_discovery.is_http_link(item):
                outcomes.append(await _check_link(db, item, name))
            else:
                # Market and hosted servers are checked by the Gateway on every call.
                outcomes.append(RecheckOutcome(item.id, name, True, "ok"))
        except Exception:
            logger.warning("mcp_recheck: check failed item=%s", item.id, exc_info=True)
            outcomes.append(RecheckOutcome(item.id, name, False, "mcp_unreachable"))
    return outcomes


def format_outcomes(
    outcomes: list[RecheckOutcome],
    *,
    server: str | None,
    new_tools: list[str],
    deferred: bool = False,
) -> str:
    if not outcomes:
        if server:
            return f"No MCP server matching '{server}' is attached to this room for you."
        return "No MCP servers are attached to this room for you."
    from app.core.mcp_gateway import _MCP_FAILURE_REASON

    lines: list[str] = []
    for outcome in outcomes:
        if outcome.available:
            state = "available (check passed)" if outcome.code == "verified" else "available"
            lines.append(f"- {outcome.name}: {state}.")
            continue
        reason = _MCP_FAILURE_REASON.get(outcome.code, "the check did not pass")
        if outcome.code in {"owner_sign_in", "runtime_stopped", "cooldown"}:
            reason = "not available"
        tail = f" — {outcome.remedy}" if outcome.remedy else ""
        lines.append(f"- {outcome.name}: {reason}{tail}.")
    if new_tools:
        shown = ", ".join(new_tools[:20]) + (" …" if len(new_tools) > 20 else "")
        if deferred:
            lines.append(f"New tools, load the ones you need with load_tools: {shown}.")
        else:
            lines.append(f"New tools in your list from the next step: {shown}.")
    if any(not outcome.available for outcome in outcomes):
        lines.append(
            "Do not work around an unavailable server with raw HTTP or guessed Secrets. "
            "If the task cannot go on without it, say so in your report."
        )
    return "\n".join(lines)


Rediscover = Callable[[], Awaitable[tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]]]


@dataclass
class McpRecheck:
    """One session's ``mcp_recheck``: checks, then refreshes the live tool lists.

    ``ant``/``oai``/``bindings`` are the very objects the tool loop offers and
    dispatches from; they are updated in place, and ``version`` is bumped so the
    loop rebuilds its tool schemas.
    """

    room_id: UUID
    user_id: UUID
    agent_id: UUID | None
    ant: list[dict[str, Any]]
    oai: list[dict[str, Any]]
    bindings: dict[str, Any]
    rediscover: Rediscover
    #: The session's deferred-tool offer: a large set of new MCP tools joins
    #: its ``load_tools`` catalogue instead of the full tool list.
    tool_offer: Any = None
    version: int = 0
    _calls: int = field(default=0, repr=False)

    def schema(self, fmt: Fmt) -> dict[str, Any]:
        return recheck_schema(fmt)

    async def refresh_tools(self) -> tuple[list[str], bool]:
        """Re-run discovery and swap in the new lists.

        Returns the added tool names and whether they went behind ``load_tools``.
        """
        from app.core.tool_offer import MCP_DEFER_MIN_CHARS, mcp_schema_chars, schema_name

        before = set(self.bindings)
        ant, oai, bindings = await self.rediscover()
        self.ant[:] = list(ant)
        self.oai[:] = list(oai)
        self.bindings.clear()
        self.bindings.update(bindings)
        added = sorted(set(self.bindings) - before)
        deferred = False
        if added and self.tool_offer is not None:
            new_schemas = [schema for schema in self.ant if schema_name(schema) in added]
            if mcp_schema_chars(new_schemas) >= MCP_DEFER_MIN_CHARS:
                self.tool_offer.deferred = frozenset(self.tool_offer.deferred | set(added))
                deferred = True
        if set(self.bindings) != before:
            self.version += 1
        return added, deferred

    async def run(self, db: AsyncSession, args: Mapping[str, Any] | None) -> str:
        self._calls += 1
        raw = (args or {}).get("server") if isinstance(args, Mapping) else None
        server = str(raw).strip() if isinstance(raw, str) and raw.strip() else None
        outcomes = await recheck_room_mcp(
            db,
            room_id=self.room_id,
            user_id=self.user_id,
            agent_id=self.agent_id,
            server=server,
        )
        added: list[str] = []
        deferred = False
        try:
            added, deferred = await self.refresh_tools()
        except Exception:
            logger.warning("mcp_recheck: rediscovery failed room=%s", self.room_id, exc_info=True)
        logger.info(
            "mcp_recheck room=%s checked=%d available=%d new_tools=%d",
            self.room_id,
            len(outcomes),
            sum(1 for outcome in outcomes if outcome.available),
            len(added),
        )
        return format_outcomes(outcomes, server=server, new_tools=added, deferred=deferred)


__all__ = [
    "FORCE_COOLDOWN_SECONDS",
    "MCP_RECHECK",
    "McpRecheck",
    "RecheckOutcome",
    "format_outcomes",
    "recheck_room_mcp",
    "recheck_schema",
]
