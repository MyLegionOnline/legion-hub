"""propose_task card actions against PostgreSQL (internal design notes E2).

Approve / reject / edit through the chat API, the task they create and who
coordinates it (R4). Dispatch to the proxy loop, the workspace archive write
and the revision turn are stubbed; the real preflight (prepare_task_dispatch)
runs, so the coordinator it resolves is the one a real dispatch would use.

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest -m db tests/test_task_proposal_actions_db.py
"""

from __future__ import annotations

import asyncio
import uuid
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from app.core.task_proposal import add_draft, load_drafts, store_drafts
from app.models.message import TASK_PROPOSAL_DECIDED, Message
from app.models.task import TASK_ORIGIN_AGENT_PROPOSED, Task
from app.schemas.task_proposal import TaskProposalSpec
from tests.test_pipeline_runs_db import db, needs_db  # noqa: F401 — fixtures

pytestmark = [pytest.mark.db, needs_db, pytest.mark.asyncio]


async def _user(db) -> uuid.UUID:  # noqa: F811
    user_id = uuid.uuid4()
    await db.execute(text(
        'INSERT INTO "user" (id, email, hashed_password, is_active, two_factor_enabled) '
        "VALUES (:id, :email, 'x', true, false)"), {"id": str(user_id), "email": f"{user_id}@t.com"})
    return user_id


async def _agent(db, owner_id, nickname) -> uuid.UUID:  # noqa: F811
    agent_id = uuid.uuid4()
    await db.execute(text(
        "INSERT INTO agent (id, nickname, agent_uid, agent_type, status, version, "
        "update_policy, short_description, owner_id, token) "
        "VALUES (:id, :nick, :uid, 'internal', 'offline', '1', 'manual', '', :oid, :tok)"),
        {"id": str(agent_id), "nick": nickname, "uid": f"t-{agent_id}", "oid": str(owner_id),
         "tok": f"k-{agent_id}"})
    return agent_id


async def _world(db, room_type: str):  # noqa: F811
    """A room of *room_type* with its agents, the user and an open p2 dialogue."""
    import json

    from app.models.session.user_agent import UserAgentSessionP2

    user_id = await _user(db)
    room_id = uuid.uuid4()
    dev = await _agent(db, user_id, "dev")
    agents = {"dev": dev}
    coordinator = None
    if room_type == "group":
        agents["qa"] = await _agent(db, user_id, "qa")
        coordinator = agents["cm"] = await _agent(db, user_id, "cm")
    await db.execute(text(
        "INSERT INTO room (id, name, type, room_type, has_coordinator, coordinator_config, "
        "creator_id, state) VALUES (:id, 'test', :t, :rt, :hc, CAST(:cfg AS JSON), :cid, 'PLANNING')"),
        {"id": str(room_id), "t": room_type, "rt": room_type, "hc": coordinator is not None,
         "cfg": json.dumps({"agent_id": str(coordinator)} if coordinator else {}),
         "cid": str(user_id)})
    for agent_id in agents.values():
        await db.execute(text("INSERT INTO roomagentlink (room_id, agent_id) VALUES (:r, :a)"),
                         {"r": str(room_id), "a": str(agent_id)})
    await db.execute(text("INSERT INTO roomuserlink (room_id, user_id) VALUES (:r, :u)"),
                     {"r": str(room_id), "u": str(user_id)})
    session = UserAgentSessionP2(
        room_id=room_id, kind="user_agent_p2", user_id=user_id, agent_id=dev, context_snapshot={},
    )
    db.add(session)
    await db.commit()
    return room_id, user_id, agents, session


async def _propose(db, session, *, assignee, title="Fix login refresh", replaces=None):  # noqa: F811
    await db.refresh(session)
    spec = TaskProposalSpec(
        title=title,
        problem="The session drops after a token refresh.",
        context="auth/refresh.py",
        acceptance_criteria=["Refresh keeps the session"],
        replaces_proposal_id=replaces,
    )
    drafts, draft, _replaced = add_draft(
        load_drafts(session.context_snapshot), spec,
        proposing_agent_id=session.agent_id, assignee_agent_id=assignee,
    )
    store_drafts(session, drafts)
    db.add(session)
    await db.commit()
    return draft


@pytest.fixture
def stubs(monkeypatch):
    """No workspace, no proxy loop, no quota: record what would have happened."""
    import app.core.plan_dialogue as pd
    import app.core.proxy_session as ps
    import app.core.room_storage as rs
    import app.core.work_gates as wg

    seen: dict = {"archives": [], "dispatched": [], "turns": []}

    async def fake_archive(room_id, task_id, session, db, **kw):
        seen["archives"].append({"task_id": task_id, "session_id": session.id, **kw})
        return f".legion/plans/task-{task_id}.md"

    async def fake_request_dispatch(task, room_id, db, **kw):
        # The real preflight: the coordinator a real dispatch would get.
        ctx = await ps.prepare_task_dispatch(task, db)
        seen["dispatched"].append({"task_id": task.id, "chat_master": ctx.chat_master_agent_id,
                                   "source": kw.get("source")})
        return "started"

    async def no_refusal(room_id, db):
        return None

    async def fake_turn(session_id, model_text):
        seen["turns"].append((session_id, model_text))

    import app.api.v1.chat as chat_api

    monkeypatch.setattr(pd, "archive_for_task", fake_archive)
    monkeypatch.setattr(ps, "request_task_dispatch", fake_request_dispatch)
    monkeypatch.setattr(rs, "room_storage_refusal", no_refusal)
    monkeypatch.setattr(wg, "work_refusal", no_refusal)
    monkeypatch.setattr(chat_api, "_bg_revise_proposal", fake_turn)
    return seen


@pytest_asyncio.fixture
async def make_client(db):  # noqa: F811
    import httpx
    from fastapi import FastAPI

    from app.api import deps
    from app.api.v1 import chat
    from app.db.session import get_session
    from app.models.user import User

    clients = []

    async def factory(user_id):
        user = await db.get(User, user_id)
        app = FastAPI()
        app.include_router(chat.router, prefix="/api/v1/chat")

        async def session_override():
            yield db

        app.dependency_overrides[get_session] = session_override
        async def current_user():
            # A failed request rolls the shared session back and expires the
            # user loaded by an earlier one.
            await db.refresh(user)
            return user

        app.dependency_overrides[deps.get_current_user] = current_user
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        clients.append(c)
        return c

    yield factory
    for c in clients:
        await c.aclose()


def _url(sid, draft, action):
    return f"/api/v1/chat/sessions/{sid}/task_proposals/{draft.proposal_id}/{action}"


async def _decisions(db, room_id):  # noqa: F811
    rows = (
        await db.execute(
            select(Message)
            .where(Message.room_id == room_id, Message.event_type == TASK_PROPOSAL_DECIDED)
            .order_by(Message.timestamp)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    return [m.event_metadata for m in rows]


async def _stored(db, session):  # noqa: F811
    await db.refresh(session)
    return load_drafts(session.context_snapshot)


async def test_direct_room_approve_creates_task_coordinated_by_the_agent(db, stubs, make_client):  # noqa: F811
    room_id, user_id, agents, session = await _world(db, "direct")
    sid = session.id
    draft = await _propose(db, session, assignee=agents["dev"])
    client = await make_client(user_id)

    res = await client.post(_url(sid, draft, "approve"))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "approved" and body["dispatch"] == "scheduled"
    assert body["dispatch_error"] is None and body["idempotent"] is False

    task = await db.get(Task, uuid.UUID(body["task_id"]))
    assert task.goal_id is None and task.origin == TASK_ORIGIN_AGENT_PROPOSED
    assert task.origin_session_id == sid
    assert task.assigned_agent_id == agents["dev"] == task.created_by_agent_id
    assert "## Acceptance criteria" in task.description and "Refresh keeps" in task.description

    # R4: the room's only agent coordinates; nothing written to the room.
    assert stubs["dispatched"] == [
        {"task_id": task.id, "chat_master": agents["dev"], "source": "propose_task_approve"}
    ]
    from app.models.room import Room

    room = await db.get(Room, room_id)
    await db.refresh(room)
    assert not (room.coordinator_config or {}).get("agent_id") and not room.has_coordinator

    # The archive got the approved spec, before the dispatch.
    (archive,) = stubs["archives"]
    assert archive["task_id"] == task.id and archive["session_id"] == sid
    assert archive["approved_spec"] == task.description and archive["goal_id"] is None

    (stored,) = await _stored(db, session)
    assert stored.status == "approved" and stored.task_id == task.id
    (decided,) = await _decisions(db, room_id)
    assert decided["status"] == "approved" and decided["task_id"] == str(task.id)
    assert decided["dispatch"] == "scheduled"

    # A second click: the same task, nothing new.
    res = await client.post(_url(sid, draft, "approve"))
    assert res.status_code == 200 and res.json()["task_id"] == str(task.id)
    assert res.json()["idempotent"] is True
    count = (await db.execute(
        select(Task).where(Task.origin_session_id == sid)
    )).scalars().all()
    assert len(count) == 1 and len(stubs["dispatched"]) == 1


async def test_group_room_assignee_is_another_agent_reviewed_by_chatmaster(db, stubs, make_client):  # noqa: F811
    room_id, user_id, agents, session = await _world(db, "group")
    sid = session.id
    draft = await _propose(db, session, assignee=agents["qa"])
    client = await make_client(user_id)

    res = await client.post(_url(sid, draft, "approve"))
    assert res.status_code == 200, res.text
    task = await db.get(Task, uuid.UUID(res.json()["task_id"]))
    assert task.assigned_agent_id == agents["qa"] and task.created_by_agent_id == agents["dev"]
    assert stubs["dispatched"][0]["chat_master"] == agents["cm"]


async def test_approve_after_dialogue_closed_and_dispatch_refusal(db, stubs, make_client, monkeypatch):  # noqa: F811
    from datetime import datetime, timezone

    import app.core.proxy_session as ps

    room_id, user_id, agents, session = await _world(db, "direct")

    sid = session.id
    draft = await _propose(db, session, assignee=agents["dev"])
    session.closed_at = datetime.now(timezone.utc)
    session.close_reason = "task_done"
    db.add(session)
    await db.commit()

    async def refuse(task, room_id, db, **kw):
        raise ps.TaskDispatchPreflightError("work_hours_exhausted", "no hours")

    monkeypatch.setattr(ps, "request_task_dispatch", refuse)
    client = await make_client(user_id)
    res = await client.post(_url(sid, draft, "approve"))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["task_id"] and body["dispatch"] == "not_scheduled"
    assert body["dispatch_error"] == "work_hours_exhausted"
    assert await db.get(Task, uuid.UUID(body["task_id"])) is not None
    (stored,) = await _stored(db, session)
    assert stored.status == "approved" and stored.dispatch_error == "work_hours_exhausted"
    (decided,) = await _decisions(db, room_id)
    assert decided["dispatch_error"] == "work_hours_exhausted"

    # The board, not a stale snapshot, answers a later click: no duplicate.
    await db.refresh(session)
    session.context_snapshot = {}
    db.add(session)
    await db.commit()
    await _propose(db, session, assignee=agents["dev"])
    (again,) = load_drafts(session.context_snapshot)
    res = await client.post(_url(sid, again, "approve"))
    assert res.status_code == 200 and res.json()["task_id"] == body["task_id"]
    assert res.json()["idempotent"] is True


async def test_reject_then_no_approve(db, stubs, make_client):  # noqa: F811
    room_id, user_id, agents, session = await _world(db, "direct")
    sid = session.id
    draft = await _propose(db, session, assignee=agents["dev"])
    client = await make_client(user_id)

    res = await client.post(_url(sid, draft, "reject"))
    assert res.status_code == 200 and res.json()["status"] == "rejected"
    res = await client.post(_url(sid, draft, "reject"))
    assert res.status_code == 200 and res.json()["idempotent"] is True
    res = await client.post(_url(sid, draft, "approve"))
    assert res.status_code == 409 and res.json()["detail"]["code"] == "proposal_rejected"
    assert (await db.execute(select(Task).where(Task.origin_session_id == sid))).first() is None
    assert [d["status"] for d in await _decisions(db, room_id)] == ["rejected"]
    res = await client.post(
        f"/api/v1/chat/sessions/{sid}/task_proposals/{uuid.uuid4()}/reject"
    )
    assert res.status_code == 404


async def test_edit_sends_revision_turn_and_new_revision_supersedes(db, stubs, make_client):  # noqa: F811
    room_id, user_id, agents, session = await _world(db, "direct")
    sid = session.id
    draft = await _propose(db, session, assignee=agents["dev"])
    client = await make_client(user_id)

    res = await client.post(_url(sid, draft, "edit"), json={"text": "  Also cover logout.  "})
    assert res.status_code == 202, res.text
    await asyncio.sleep(0)  # the revision turn is a background task
    ((turn_session, model_text),) = stubs["turns"]
    assert turn_session == sid
    assert f"[The user asked to revise task proposal {draft.proposal_id}]: Also cover logout." in model_text
    assert f"replaces_proposal_id={draft.proposal_id}" in model_text
    shown = (await db.execute(
        select(Message).where(Message.room_id == room_id, Message.sender_user_id == user_id)
    )).scalars().all()
    assert [m.content for m in shown] == ["Also cover logout."]
    assert shown[0].event_metadata["kind"] == "task_proposal_revision"

    # The agent's answer: a new revision through replaces_proposal_id.
    await db.refresh(session)
    second = await _propose(db, session, assignee=agents["dev"], title="Fix login and logout",
                            replaces=draft.proposal_id)
    assert second.revision == 2
    res = await client.post(_url(sid, draft, "approve"))
    assert res.status_code == 409 and res.json()["detail"]["code"] == "proposal_superseded"
    res = await client.post(_url(sid, draft, "edit"), json={"text": "more"})
    assert res.status_code == 409
    res = await client.post(_url(sid, second, "approve"))
    assert res.status_code == 200
    task = await db.get(Task, uuid.UUID(res.json()["task_id"]))
    assert task.title == "Fix login and logout"

    res = await client.post(_url(sid, second, "edit"), json={"text": ""})
    assert res.status_code == 422


async def test_strangers_and_wrong_dialogues_are_refused(db, stubs, make_client):  # noqa: F811
    room_id, user_id, agents, session = await _world(db, "direct")
    sid = session.id
    draft = await _propose(db, session, assignee=agents["dev"])
    stranger = await _user(db)
    await db.commit()
    client = await make_client(stranger)
    res = await client.post(_url(sid, draft, "approve"))
    assert res.status_code == 403
    assert (await db.execute(select(Task).where(Task.origin_session_id == sid))).first() is None
