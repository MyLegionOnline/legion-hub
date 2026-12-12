"""ChatMaster pipeline tools and proposal cards against PostgreSQL (internal design notes E7).

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_cm_tools_db.py
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from tests.test_pipeline_api_db import SPEC, client, needs_db  # noqa: F401 — fixtures
from tests.test_pipeline_runs_db import db, dispatched  # noqa: F401 — fixtures

pytestmark = [pytest.mark.db, needs_db, pytest.mark.asyncio]


def _ctx(db, client):  # noqa: F811
    room_id = uuid.UUID(client.room.rsplit("/", 1)[-1])
    return SimpleNamespace(room_id=room_id, session_id=uuid.uuid4(), db=db, actor_agent_id=None)


async def _tool(tool_name: str, ctx, **args) -> str:
    from app.core.tools import REGISTRY

    return await REGISTRY.get(tool_name).execute(ctx, args)


async def _message(db, message_id):  # noqa: F811
    from app.models.message import Message

    msg = await db.get(Message, message_id)
    await db.refresh(msg)
    return msg


async def _last_proposal(db, room_id):  # noqa: F811
    from sqlalchemy import select

    from app.core.pipelines.proposals import PIPELINE_PROPOSED
    from app.models.message import Message

    return (
        await db.execute(
            select(Message)
            .where(Message.room_id == room_id, Message.event_type == PIPELINE_PROPOSED)
            .order_by(Message.timestamp.desc())
        )
    ).scalars().first()


async def test_propose_save_list_and_run(db, client, dispatched):  # noqa: F811
    ctx = _ctx(db, client)
    base = client.room

    text = await _tool("pipeline_list", ctx)
    assert "no pipelines yet" in text and "can be bound to (not the ChatMaster): @a" in text

    bad = {**SPEC, "nodes": [{**SPEC["nodes"][0], "prompt": "{{input.breif}}"}]}
    text = await _tool("pipeline_propose", ctx, name="Ship", spec=bad)
    assert text.startswith("Error: nothing was proposed")
    assert "input.breif" in text
    assert await _last_proposal(db, ctx.room_id) is None

    text = await _tool("pipeline_propose", ctx, spec=SPEC)
    assert "name: required" in text

    text = await _tool("pipeline_propose", ctx, name="Ship", description="Builds and ships",
                       spec=SPEC, roles={"dev": "@A", "ghost": "x"})
    assert "card for 'Ship' is in the chat" in text and "dev → @a" in text
    assert "roles.ghost: not a role of this spec" in text
    msg = await _last_proposal(db, ctx.room_id)
    md = msg.event_metadata
    assert md["status"] == "pending" and md["name"] == "Ship" and md["pipeline_id"] is None
    assert md["roles"] == {"dev": client.agent_id}
    assert md["spec"]["settings"]["final_review"] is True  # normalized
    assert md["session_id"] == str(ctx.session_id)

    # Nothing is saved until the person presses Save.
    assert (await client.get(f"{base}/pipelines")).json() == []
    res = await client.post(f"{base}/pipelines/proposals/{msg.id}/save", json={"name": "Ship v1"})
    assert res.status_code == 200, res.text
    saved = res.json()
    assert saved["name"] == "Ship v1" and saved["roles"] == {"dev": client.agent_id}
    assert saved["description"] == "Builds and ships" and saved["current_version"] == 1
    md = (await _message(db, msg.id)).event_metadata
    assert md["status"] == "saved" and md["saved_pipeline_id"] == saved["id"] and md["saved_version"] == 1

    res = await client.post(f"{base}/pipelines/proposals/{msg.id}/save", json={})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "already_saved"
    assert res.json()["detail"]["pipeline_id"] == saved["id"]

    text = await _tool("pipeline_list", ctx)
    assert "Ship v1" in text and "dev → @a" in text and "never run" in text

    text = await _tool("pipeline_run", ctx, pipeline="ship V1", input={})
    assert text.startswith("Error: the run did not start") and "input" in text
    text = await _tool("pipeline_run", ctx, pipeline="Ship v1", input={"brief": "a page"},
                       idempotency_key="k1")
    assert text.startswith("Run ") and "started" in text
    run_id = text.split()[1]
    text = await _tool("pipeline_run", ctx, pipeline=saved["id"], input={"brief": "a page"},
                       idempotency_key="k1")
    assert "already exists" in text and run_id in text

    run = (await client.get(f"{base}/pipeline-runs/{run_id}")).json()
    assert run["trigger_type"] == "agent" and run["status"] == "running"

    text = await _tool("pipeline_get", ctx, run_id=run_id)
    assert f"Run {run_id}" in text and "running" in text and "- build:" in text
    text = await _tool("pipeline_get", ctx, pipeline="Ship v1")
    assert '"key": "build"' in text and "Recent runs:" in text and run_id in text
    assert (await _tool("pipeline_get", ctx, pipeline="nope")).startswith("Error:")
    assert (await _tool("pipeline_get", ctx, run_id=str(uuid.uuid4()))).startswith("Error:")


async def test_change_proposal_makes_a_new_version_and_detects_a_stale_base(db, client):  # noqa: F811
    ctx = _ctx(db, client)
    base = client.room
    res = await client.post(f"{base}/pipelines", json={"name": "Ship", "spec": SPEC,
                                                        "roles": {"dev": client.agent_id}})
    pid = res.json()["id"]

    v2 = {**SPEC, "settings": {"final_review": False}}
    text = await _tool("pipeline_propose", ctx, pipeline="Ship", spec=v2)
    assert "it would become v2" in text
    msg = await _last_proposal(db, ctx.room_id)
    md = msg.event_metadata
    assert md["pipeline_id"] == pid and md["base_version"] == 1 and md["name"] == "Ship"
    assert md["roles"] == {"dev": client.agent_id}  # kept from the binding

    # The person edits the template in the tab meanwhile.
    edited = {**SPEC, "settings": {"run_timeout_min": 30}}
    assert (await client.patch(f"{base}/pipelines/{pid}", json={"spec": edited})).json()["current_version"] == 2
    res = await client.post(f"{base}/pipelines/proposals/{msg.id}/save", json={})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "stale"
    res = await client.post(f"{base}/pipelines/proposals/{msg.id}/save", json={"force": True})
    assert res.status_code == 200, res.text
    assert res.json()["current_version"] == 3 and res.json()["name"] == "Ship"
    assert res.json()["spec"]["settings"]["final_review"] is False

    assert (await _tool("pipeline_propose", ctx, pipeline="missing", spec=SPEC)).startswith("Error:")


async def test_dismiss_and_role_binding_on_save(db, client):  # noqa: F811
    ctx = _ctx(db, client)
    base = client.room
    await _tool("pipeline_propose", ctx, name="Later", spec=SPEC)
    msg = await _last_proposal(db, ctx.room_id)
    assert msg.event_metadata["roles"] == {"dev": None}
    res = await client.post(f"{base}/pipelines/proposals/{msg.id}/dismiss")
    assert res.status_code == 200 and res.json()["status"] == "dismissed"
    res = await client.post(f"{base}/pipelines/proposals/{msg.id}/save", json={})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "already_dismissed"

    await _tool("pipeline_propose", ctx, name="Now", spec=SPEC)
    msg = await _last_proposal(db, ctx.room_id)
    res = await client.post(f"{base}/pipelines/proposals/{msg.id}/save",
                            json={"roles": {"dev": str(uuid.uuid4())}})
    assert res.status_code == 422  # not an agent of the room; nothing saved
    assert (await _message(db, msg.id)).event_metadata["status"] == "pending"
    res = await client.post(f"{base}/pipelines/proposals/{msg.id}/save",
                            json={"roles": {"dev": client.agent_id}})
    assert res.status_code == 200 and res.json()["roles"] == {"dev": client.agent_id}

    res = await client.post(f"{base}/pipelines/proposals/{uuid.uuid4()}/save", json={})
    assert res.status_code == 404


async def test_conditional_spec_is_proposed_and_saved(db, client):  # noqa: F811
    """internal design notes E2."""
    ctx = _ctx(db, client)
    base = client.room
    spec = {
        "roles": {"dev": {}},
        "nodes": [
            {"key": "check", "type": "agent", "role": "dev", "prompt": "Check",
             "output_schema": {"type": "object", "required": ["ok"],
                               "properties": {"ok": {"type": "boolean"}}}},
            {"key": "notify", "type": "agent", "role": "dev", "when": "nodes.check.output.ok",
             "prompt": "Notify"},
            {"key": "repair", "type": "agent", "role": "dev", "when": "not nodes.check.output.ok",
             "prompt": "Repair"},
        ],
    }
    text = await _tool("pipeline_propose", ctx, name="Watch", spec=spec, roles={"dev": "a"})
    assert "card for 'Watch' is in the chat" in text, text
    assert "repair runs only when not nodes.check.output.ok" in text
    msg = await _last_proposal(db, ctx.room_id)
    md = msg.event_metadata
    assert md["conditions"] == [
        {"node": "notify", "when": "nodes.check.output.ok"},
        {"node": "repair", "when": "not nodes.check.output.ok"},
    ]
    # The condition made check a dependency in the normalized spec.
    by_key = {n["key"]: n for n in md["spec"]["nodes"]}
    assert by_key["repair"]["depends_on"] == ["check"]

    res = await client.post(f"{base}/pipelines/proposals/{msg.id}/save", json={})
    assert res.status_code == 200, res.text
    saved = {n["key"]: n for n in res.json()["spec"]["nodes"]}
    assert saved["notify"]["when"] == "nodes.check.output.ok"
    assert saved["repair"]["when"] == "not nodes.check.output.ok"

    text = await _tool("pipeline_get", ctx, pipeline="Watch")
    assert "notify runs only when nodes.check.output.ok" in text
