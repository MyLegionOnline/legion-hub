"""Tell ChatMaster what the person did with its pipeline cards.

A pipeline or trigger card is resolved by a button (Save / Create / Apply /
Dismiss) between ChatMaster's turns, so the model never sees it: on the next
turn it still spoke of the card as waiting. ``take_card_outcomes`` collects
the cards resolved since they were last reported, marks them reported and
returns one note the turn puts ahead of the person's message.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pipelines.proposals import PIPELINE_PROPOSED, PROPOSAL_DISMISSED, PROPOSAL_SAVED
from app.core.pipelines.trigger_proposals import ACTION_UPDATE, PIPELINE_TRIGGER_PROPOSED, WHAT
from app.models.message import Message
from app.models.pipeline import TRIGGER_PIPELINE_FINISHED, TRIGGER_WEBHOOK, PipelineDef, PipelineTrigger

# Older cards are not news any more; the cap keeps one note short.
LOOKBACK = timedelta(days=7)
SCAN_LIMIT = 50
NOTE_LINES = 5
REPORTED_KEY = "cm_notified_at"


def _line(event_type: str, md: dict[str, Any]) -> str:
    name = md.get("pipeline_name") or md.get("name") or "?"
    status = md.get("status")
    if event_type == PIPELINE_TRIGGER_PROPOSED:
        what = WHAT.get(md.get("type") or "cron", "trigger")
        action = "change the" if md.get("action") == ACTION_UPDATE else "add a"
        head = f"- card to {action} {what} of pipeline {name!r}: "
        if status == PROPOSAL_SAVED:
            verb = "applied" if md.get("action") == ACTION_UPDATE else "created"
            return head + (f"the person {verb} it (trigger {md.get('saved_trigger_id')}); the Triggers "
                           "tab may have changed it since, pipeline_triggers shows the current state.")
        return head + "the person dismissed it; nothing changed."
    head = f"- pipeline card {name!r}: "
    if status == PROPOSAL_SAVED:
        return head + (f"the person saved it as v{md.get('saved_version')} "
                       f"(pipeline {md.get('saved_pipeline_id')}).")
    return head + "the person dismissed it; nothing was saved."


def _resolved_at(md: dict[str, Any]) -> Optional[datetime]:
    try:
        value = datetime.fromisoformat(str(md.get("resolved_at")))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def take_card_outcomes(
    room_id: UUID,
    db: AsyncSession,
    *,
    since: Optional[datetime] = None,
    now: Optional[datetime] = None,
) -> str:
    """The note for the cards resolved and not yet reported, or ``""``.

    ``since`` — only cards resolved after it (the dialogue's start): a card
    pressed before this conversation is old news for it. Marks the reported
    ones in the same DB session; the caller's commit keeps it.
    """
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    rows = (
        await db.execute(
            select(Message)
            .where(
                Message.room_id == room_id,
                Message.event_type.in_((PIPELINE_PROPOSED, PIPELINE_TRIGGER_PROPOSED)),
                Message.timestamp >= (now - LOOKBACK).replace(tzinfo=None),
            )
            .order_by(Message.timestamp.desc())
            .limit(SCAN_LIMIT)
        )
    ).scalars().all()
    rows = list(reversed(rows))  # the newest cards, told in the order they came
    lines: list[str] = []
    for msg in rows:
        md = dict(msg.event_metadata or {})
        if md.get("status") not in (PROPOSAL_SAVED, PROPOSAL_DISMISSED) or md.get(REPORTED_KEY):
            continue
        resolved = _resolved_at(md)
        if since is not None and (resolved is None or resolved < since):
            continue
        lines.append(_line(msg.event_type, md))
        md[REPORTED_KEY] = now.isoformat()
        msg.event_metadata = md  # a new dict: JSON columns do not track in-place edits
        db.add(msg)
    if not lines:
        return ""
    if len(lines) > NOTE_LINES:
        lines = lines[-NOTE_LINES:]
    return "[Since your last reply the person acted on your cards:\n" + "\n".join(lines) + "]"


# ---------------------------------------------------------------------------
# Trigger changes made anywhere (the Triggers tab, cards, archiving, deletion)
# ---------------------------------------------------------------------------

SEEN_KEY = "pipeline_triggers_seen"
CHANGE_LINES = 8


def _short_json(value: Any, limit: int = 120) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _describe(trig: PipelineTrigger, names: Optional[dict] = None) -> str:
    c = trig.config or {}
    state = "on" if trig.enabled else "off"
    if trig.type == TRIGGER_PIPELINE_FINISHED:
        from app.core.pipelines import chain as pchain

        source = str(c.get("source_pipeline_id") or "")
        return f"{state}, {pchain.describe(c, (names or {}).get(source))}"
    if trig.type == TRIGGER_WEBHOOK:
        filters = c.get("filters") or []
        return (f"{state}, auth {c.get('auth') or 'hmac'}, {len(filters)} filter(s), "
                f"at most {c.get('max_runs_per_hour') or 30} runs/hour")
    from app.core.pipelines.triggers import schedule_text

    return f"{state}, {schedule_text(c)} in {c.get('timezone') or 'UTC'}, input {_short_json(c.get('input') or {})}"


def _signature(trig: PipelineTrigger) -> str:
    # What a person sets; not the clock fields (next_fire_at, cursor …).
    raw = json.dumps({"e": bool(trig.enabled), "c": trig.config or {}}, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


async def room_trigger_states(room_id: UUID, db: AsyncSession) -> dict[str, dict[str, str]]:
    """Every trigger of the room's pipelines, as stored in the session snapshot."""
    rows = (
        await db.execute(
            select(PipelineTrigger, PipelineDef.name)
            .join(PipelineDef, PipelineDef.id == PipelineTrigger.def_id)
            .where(PipelineDef.room_id == room_id)
        )
    ).all()
    # Chain triggers name their source: every pipeline of the room, archived too.
    names = {str(i): n for i, n in (
        await db.execute(select(PipelineDef.id, PipelineDef.name).where(PipelineDef.room_id == room_id))
    ).all()} if any(t.type == TRIGGER_PIPELINE_FINISHED for t, _n in rows) else {}
    return {
        str(trig.id): {
            "p": name, "t": trig.type, "s": _signature(trig),
            "k": str(trig.secret_ref or ""), "d": _describe(trig, names),
        }
        for trig, name in rows
    }


def trigger_change_lines(seen: dict[str, dict[str, str]], now: dict[str, dict[str, str]]) -> list[str]:
    """What changed between two snapshots, one line per trigger."""
    def what(state: dict[str, str]) -> str:
        return WHAT.get(state.get("t") or "", "trigger")

    lines: list[str] = []
    for tid, cur in now.items():
        old = seen.get(tid)
        if old is None:
            lines.append(f"- new {what(cur)} {tid} of pipeline {cur['p']!r}: {cur['d']}.")
            continue
        changed = old.get("s") != cur["s"]
        new_key = bool(old.get("k")) and old.get("k") != cur.get("k")
        if changed or new_key:
            line = f"- {what(cur)} {tid} of pipeline {cur['p']!r} changed, now: {cur['d']}"
            lines.append(line + ("; its key was replaced." if new_key else "."))
    for tid, old in seen.items():
        if tid not in now:
            lines.append(f"- {what(old)} {tid} of pipeline {old.get('p')!r} was deleted.")
    if lines:
        # The rest as they are now: an older belief in the history (an "on"
        # schedule since switched off) would otherwise stand.
        for tid, cur in now.items():
            old = seen.get(tid)
            if old is not None and old.get("s") == cur["s"] and old.get("k") == cur.get("k"):
                lines.append(f"- unchanged {what(cur)} {tid} of pipeline {cur['p']!r}: {cur['d']}.")
    return lines


async def turn_note(session: Any, db: AsyncSession) -> str:
    """The note ahead of a ChatMaster turn: card buttons pressed, and schedules
    or webhooks changed since its last turn. Updates the session's snapshot of
    the triggers (the caller saves the session); the first turn only records it."""
    parts: list[str] = []
    cards = await take_card_outcomes(session.room_id, db, since=getattr(session, "started_at", None))
    if cards:
        parts.append(cards)
    snap = dict(session.context_snapshot or {})
    seen = snap.get(SEEN_KEY)
    now = await room_trigger_states(session.room_id, db)
    if isinstance(seen, dict):
        lines = trigger_change_lines(seen, now)
        if lines:
            if len(lines) > CHANGE_LINES:
                lines = lines[:CHANGE_LINES] + [f"- … and {len(lines) - CHANGE_LINES} more; see pipeline_triggers."]
            parts.append("[Since your last reply these pipeline triggers changed "
                         "(the Triggers tab or your cards):\n" + "\n".join(lines) + "]")
    if seen != now:
        snap[SEEN_KEY] = now
        session.context_snapshot = snap
    return "\n".join(parts)


__all__ = [
    "take_card_outcomes", "REPORTED_KEY", "SEEN_KEY", "room_trigger_states",
    "trigger_change_lines", "turn_note",
]
