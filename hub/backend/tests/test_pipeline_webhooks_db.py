"""Pipeline webhook triggers against PostgreSQL (internal design notes E9).

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_webhooks_db.py
"""

from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import func, select

from app.core.pipelines import triggers as ptriggers
from app.core.pipelines import webhooks as wh
from app.models.message import Message
from app.models.pipeline import TRIGGER_WEBHOOK, PipelineRun, PipelineTrigger
from app.models.secret import SecretBinding, SecretState, UserSecret
from tests.test_pipeline_api_db import client  # noqa: F401 — fixture
from tests.test_pipeline_runs_db import _pipeline, _room, db, dispatched  # noqa: F401
from tests.test_pipeline_runs_db import pytestmark  # noqa: F401 — db marks

SPEC = {
    "input_schema": {"type": "object", "required": ["topic"],
                     "properties": {"topic": {"type": "string"}, "repo": {"type": "string"}}},
    "roles": {"dev": {"description": "Writes"}},
    "nodes": [{"key": "write", "type": "agent", "role": "dev", "prompt": "Write {{input.topic}}"}],
}


async def _post(client, path, payload, secret=None, headers=None, raw=None, sign=True):
    body = raw if raw is not None else json.dumps(payload).encode()
    h = {"Content-Type": "application/json", **(headers or {})}
    if secret and sign:
        h["X-Legion-Signature-256"] = wh.sign(secret, body)
    return await client.post(path, content=body, headers=h)


async def _runs(db, def_id) -> list[PipelineRun]:  # noqa: F811
    return list((
        await db.execute(
            select(PipelineRun).where(PipelineRun.def_id == def_id).order_by(PipelineRun.queued_at)
            .execution_options(populate_existing=True)
        )
    ).scalars().all())


async def _fresh(db, model, key):  # noqa: F811
    """The row as the database has it now (the session is shared with the app)."""
    return (await db.execute(
        select(model).where(model.id == key).execution_options(populate_existing=True)
    )).scalars().first()


async def _make(client, **webhook):
    base = client.room
    res = await client.post(f"{base}/pipelines", json={
        "name": "From webhook", "spec": SPEC, "roles": {"dev": client.agent_id},
    })
    assert res.status_code == 201, res.text
    pid = res.json()["id"]
    res = await client.post(f"{base}/pipelines/{pid}/triggers", json={"type": "webhook", **webhook})
    assert res.status_code == 201, res.text
    return pid, res.json()


async def test_webhook_delivery_flow(client, db, dispatched):  # noqa: F811
    pid, trig = await _make(
        client,
        filters=[{"path": "action", "op": "eq", "value": "opened"}],
        input_map={"topic": "pull_request.title"},
        input={"repo": "legion"},
        idempotency_path="$headers.X-Delivery",
        max_runs_per_hour=2,
    )
    secret, path, tid = trig["secret"], trig["path"], trig["id"]
    assert secret.startswith("lwh_") and trig["has_secret"] and trig["auth"] == "hmac"
    assert path == f"{client.room}/pipelines/{pid}/webhook/{tid}"

    # The key lives in the room's secret bindings, not in the trigger's JSON.
    row = await db.get(PipelineTrigger, UUID(tid))
    assert secret not in json.dumps(row.config)
    binding = await db.get(SecretBinding, UUID(row.secret_ref))
    assert binding.purpose in ("pipeline_webhook",) or getattr(binding.purpose, "value", None) == "pipeline_webhook"
    # Listing never shows the key again.
    listed = (await client.get(f"{client.room}/pipelines/{pid}/triggers")).json()
    assert "secret" not in listed[0] and listed[0]["type"] == "webhook"

    opened = {"action": "opened", "pull_request": {"title": "Webhooks"}}

    # Signature.
    res = await _post(client, path, opened, headers={"X-Delivery": "1"})
    assert res.status_code == 401
    res = await _post(client, path, opened, secret="lwh_wrong", headers={"X-Delivery": "1"})
    assert res.status_code == 401
    assert await _runs(db, UUID(pid)) == []

    # Filter: 202 and nothing queued.
    res = await _post(client, path, {**opened, "action": "closed"}, secret=secret, headers={"X-Delivery": "0"})
    assert res.status_code == 202 and res.json() == {"accepted": False, "reason": "filtered",
                                                     "condition": "action eq"}
    assert await _runs(db, UUID(pid)) == []

    # A delivery starts a run with the mapped input.
    res = await _post(client, path, opened, secret=secret, headers={"X-Delivery": "1"})
    assert res.status_code == 202, res.text
    first = res.json()
    assert first["accepted"] and first["created"]
    runs = await _runs(db, UUID(pid))
    assert len(runs) == 1
    run = runs[0]
    assert run.trigger_type == TRIGGER_WEBHOOK and run.input == {"repo": "legion", "topic": "Webhooks"}
    assert run.idempotency_key == f"webhook:{tid}:1"
    assert run.trigger_payload["trigger_id"] == tid and run.trigger_payload["delivery_id"] == "1"
    assert str(run.created_by) == str(row.created_by)

    # The same delivery again: the same run, nothing new.
    res = await _post(client, path, opened, secret=secret, headers={"X-Delivery": "1"})
    assert res.status_code == 200 and res.json()["run_id"] == first["run_id"]
    assert res.json()["created"] is False
    assert len(await _runs(db, UUID(pid))) == 1

    # The delivery id is required once configured.
    res = await _post(client, path, opened, secret=secret)
    assert res.status_code == 422 and res.json()["reason"] == "no_delivery_id"

    # A payload that does not make a valid input: 422, recorded, one chat line.
    for delivery in ("2", "3"):
        res = await _post(client, path, {"action": "opened", "pull_request": {}}, secret=secret,
                          headers={"X-Delivery": delivery})
        assert res.status_code == 422 and res.json()["reason"] == "invalid_input"
        assert "topic" in res.json()["errors"][0]
    out = (await client.get(f"{client.room}/pipelines/{pid}/triggers")).json()[0]
    assert "topic" in out["last_error"] and out["last_delivery"]["result"] == "invalid_input"
    lines = (await db.execute(
        select(Message).where(Message.room_id == run.room_id,
                              Message.event_type == ptriggers.PIPELINE_TRIGGER_FAILED)
    )).scalars().all()
    assert len(lines) == 1 and "Webhook run" in lines[0].content
    assert "pull_request" not in lines[0].content  # no payload detail in the chat

    # Runs an hour: the failed ones did not count — one more fits, then 429.
    res = await _post(client, path, opened, secret=secret, headers={"X-Delivery": "4"})
    assert res.status_code == 202 and res.json()["created"]
    res = await _post(client, path, opened, secret=secret, headers={"X-Delivery": "5"})
    assert res.status_code == 429 and int(res.headers["Retry-After"]) > 0
    assert len(await _runs(db, UUID(pid))) == 2
    out = (await client.get(f"{client.room}/pipelines/{pid}/triggers")).json()[0]
    assert out["last_delivery"]["result"] == "rate_limited" and out["last_error"] is None

    # Body limit and JSON.
    res = await _post(client, path, None, secret=secret, raw=b"x" * (wh.MAX_BODY_BYTES + 1))
    assert res.status_code == 413
    res = await _post(client, path, None, secret=secret, raw=b"not json")
    assert res.status_code == 400

    # Unknown trigger / pipeline.
    res = await _post(client, f"{client.room}/pipelines/{pid}/webhook/{run.id}", opened, secret=secret)
    assert res.status_code == 404


async def test_webhook_rotate_disable_delete(client, db, dispatched):  # noqa: F811
    pid, trig = await _make(client, auth="token", input={"topic": "static"})
    path, tid, old = trig["path"], trig["id"], trig["secret"]

    res = await _post(client, path, {}, headers={"X-Legion-Webhook-Token": old})
    assert res.status_code == 202 and res.json()["created"]
    # Without a delivery id every delivery is a new run.
    res = await _post(client, path, {}, headers={"Authorization": f"Bearer {old}"})
    assert res.status_code == 202 and res.json()["created"]
    runs = await _runs(db, UUID(pid))
    assert len(runs) == 2 and all(r.input == {"topic": "static"} for r in runs)
    # Token mode does not take a signature.
    res = await _post(client, path, {}, secret=old)
    assert res.status_code == 401

    old_ref = (await db.get(PipelineTrigger, UUID(tid))).secret_ref
    res = await client.post(f"{client.room}/pipelines/{pid}/triggers/{tid}/rotate-secret")
    assert res.status_code == 200, res.text
    new = res.json()["secret"]
    assert new != old
    res = await _post(client, path, {}, headers={"X-Legion-Webhook-Token": old})
    assert res.status_code == 401
    assert await _fresh(db, SecretBinding, UUID(old_ref)) is None

    res = await client.patch(f"{client.room}/pipelines/{pid}/triggers/{tid}", json={"enabled": False})
    assert res.status_code == 200 and res.json()["enabled"] is False
    res = await _post(client, path, {}, headers={"X-Legion-Webhook-Token": new})
    assert res.status_code == 202 and res.json() == {"accepted": False, "reason": "disabled"}

    # Changing the webhook keeps the key; a bad change is refused.
    res = await client.patch(f"{client.room}/pipelines/{pid}/triggers/{tid}",
                             json={"enabled": True, "filters": [{"path": "a", "op": "nope"}]})
    assert res.status_code == 422
    res = await client.patch(f"{client.room}/pipelines/{pid}/triggers/{tid}",
                             json={"enabled": True, "max_runs_per_hour": 9, "cron": None})
    assert res.status_code == 200 and res.json()["max_runs_per_hour"] == 9
    res = await client.patch(f"{client.room}/pipelines/{pid}/triggers/{tid}", json={"input": {}})
    assert res.status_code == 422  # without input_map the static input must fit
    res = await _post(client, path, {}, headers={"X-Legion-Webhook-Token": new})
    assert res.status_code == 202 and res.json()["created"]

    new_ref = (await db.get(PipelineTrigger, UUID(tid))).secret_ref
    binding = await db.get(SecretBinding, UUID(new_ref))
    secret_id = binding.secret_id
    res = await client.delete(f"{client.room}/pipelines/{pid}/triggers/{tid}")
    assert res.status_code == 204
    assert await _fresh(db, SecretBinding, UUID(new_ref)) is None
    secret_row = await _fresh(db, UserSecret, secret_id)
    assert secret_row.state in (SecretState.DELETED, SecretState.DELETED.value)

    # An archived pipeline has no webhook.
    pid2, trig2 = await _make(client, auth="token", input={"topic": "x"})
    res = await client.delete(f"{client.room}/pipelines/{pid2}")
    assert res.status_code == 204
    res = await _post(client, trig2["path"], {}, headers={"X-Legion-Webhook-Token": trig2["secret"]})
    assert res.status_code == 404


async def test_webhook_create_validation_and_room_cleanup(client, db):  # noqa: F811
    base = client.room
    res = await client.post(f"{base}/pipelines", json={
        "name": "V", "spec": SPEC, "roles": {"dev": client.agent_id},
    })
    pid = res.json()["id"]
    res = await client.post(f"{base}/pipelines/{pid}/triggers", json={"type": "webhook"})
    assert res.status_code == 422 and "topic" in res.json()["detail"]["errors"][0]
    res = await client.post(f"{base}/pipelines/{pid}/triggers",
                            json={"type": "webhook", "filters": [{"path": "", "op": "eq"}]})
    assert res.status_code == 422
    res = await client.post(f"{base}/pipelines/{pid}/triggers", json={"type": "email"})
    assert res.status_code == 422
    res = await client.post(f"{base}/pipelines/{pid}/triggers", json={})
    assert res.status_code == 422  # a cron trigger needs its schedule

    res = await client.post(f"{base}/pipelines/{pid}/triggers",
                            json={"type": "webhook", "input_map": {"topic": "title"}})
    assert res.status_code == 201
    ref = (await db.get(PipelineTrigger, UUID(res.json()["id"]))).secret_ref
    count = (await db.execute(
        select(func.count()).select_from(SecretBinding).where(SecretBinding.id == UUID(ref))
    )).scalar_one()
    assert count == 1
    await wh.drop_secrets_of_defs(db, [UUID(pid)])
    await db.commit()
    assert await _fresh(db, SecretBinding, UUID(ref)) is None
