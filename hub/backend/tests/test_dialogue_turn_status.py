"""A dialogue turn ends its live chat status (dev 2026-12-06: the last
llm_heartbeat kept "waiting for the model" and the Stop bar up for 60 s
after the reply)."""
from __future__ import annotations

import uuid

import pytest

from app.core import user_sessions as us
from app.core.events import AgentStatus


@pytest.fixture
def statuses(monkeypatch):
    sent: list[tuple] = []

    async def fake_emit(room_id, status, **kw):
        sent.append((room_id, status, kw.get("session_id"), kw.get("agent_id")))

    async def no_secret(*a, **kw):
        return None

    monkeypatch.setattr(us, "emit_status", fake_emit)
    monkeypatch.setattr(us, "_resolve_session_secret", no_secret)
    return sent


def _args():
    room, session, agent = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    return (room, session, agent), ({}, "prompt", [], "user_cm_p2", room, session, agent, object())


@pytest.mark.asyncio
async def test_turn_end_sends_done(statuses, monkeypatch):
    (room, session, agent), args = _args()

    async def impl(*a, **kw):
        return "result"

    monkeypatch.setattr(us, "_call_with_ws_loop_impl", impl)
    assert await us._call_with_ws_loop(*args, ant_ws_tools=[], oai_ws_tools=[]) == "result"
    assert statuses == [(room, AgentStatus.LLM_RESPONSE_RECEIVED, session, agent)]


@pytest.mark.asyncio
async def test_failed_turn_also_ends_the_status(statuses, monkeypatch):
    (room, session, agent), args = _args()

    async def impl(*a, **kw):
        raise RuntimeError("provider down")

    monkeypatch.setattr(us, "_call_with_ws_loop_impl", impl)
    with pytest.raises(RuntimeError):
        await us._call_with_ws_loop(*args, ant_ws_tools=[], oai_ws_tools=[])
    assert [s[1] for s in statuses] == [AgentStatus.LLM_RESPONSE_RECEIVED]
