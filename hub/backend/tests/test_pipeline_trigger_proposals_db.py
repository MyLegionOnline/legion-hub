"""ChatMaster schedules and webhooks: pipeline_triggers, pipeline_trigger_propose and
the card's save/dismiss (internal design notes E8/E9 follow-up).

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_trigger_proposals_db.py
"""

from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy import select

from app.core.pipelines import webhooks as wh
from app.core.pipelines.trigger_proposals import PIPELINE_TRIGGER_PROPOSED
from app.models.message import Message
from app.models.pipeline import PipelineTrigger
from tests.test_pipeline_api_db import SPEC, client, needs_db  # noqa: F401 — fixtures
from tests.test_pipeline_cm_tools_db import _ctx, _message, _tool
from tests.test_pipeline_runs_db import db, dispatched  # noqa: F401 — fixtures

pytestmark = [pytest.mark.db, needs_db, pytest.mark.asyncio]


async def _last(db, room_id):  # noqa: F811
    return (
        await db.execute(
            select(Message)
            .where(Message.room_id == room_id, Message.event_type == PIPELINE_TRIGGER_PROPOSED)
            .order_by(Message.timestamp.desc())
            .execution_options(populate_existing=True)
        )
    ).scalars().first()


def _expire_messages(db):  # noqa: F811
    # Not expire_all: the API client shares this session and would then read
    # expired rows outside a greenlet.
    for obj in list(db.sync_session.identity_map.values()):
        if isinstance(obj, Message):
            db.expire(obj)


async def _pipeline(client):
    res = await client.post(f"{client.room}/pipelines", json={
        "name": "Ship", "spec": SPEC, "roles": {"dev": client.agent_id},
    })
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def _set_zone(db, room_id, zone):  # noqa: F811
    from app.models.room import Room
    from app.models.user import User

    room = await db.get(Room, room_id)
    user = await db.get(User, room.creator_id)
    user.timezone = zone  # the app shares this session: set it on the loaded object
    db.add(user)
    await db.commit()


async def test_schedule_proposal_create_change_dismiss(db, client):  # noqa: F811
    ctx = _ctx(db, client)
    base = client.room
    pid = await _pipeline(client)
    await _set_zone(db, ctx.room_id, "Europe/Moscow")

    text_out = await _tool("pipeline_triggers", ctx, pipeline="Ship")
    assert "no schedules, webhooks or chain triggers" in text_out
    assert "the person's time zone Europe/Moscow" in text_out

    # Checked like the tab: cron, input, webhook-only fields.
    for args, fragment in (
        ({"type": "cron"}, "cron: a schedule is required"),
        ({"type": "cron", "cron": "* * * * *", "input": {"brief": "x"}}, "5 minutes"),
        ({"type": "cron", "cron": "0 9 * * *"}, "brief"),
        ({"type": "cron", "cron": "0 9 * * *", "input": {"brief": "x"}, "filters": [{"path": "a"}]}, "only a webhook"),
        ({"type": "sms"}, "type:"),
    ):
        out = await _tool("pipeline_trigger_propose", ctx, pipeline="Ship", **args)
        assert out.startswith("Error: nothing was proposed") and fragment in out, (args, out)
    assert await _last(db, ctx.room_id) is None

    out = await _tool("pipeline_trigger_propose", ctx, pipeline="Ship", type="cron",
                      cron="0  9 * * 1-5", input={"brief": "daily"}, note="Every weekday morning")
    assert "card to add a schedule" in out and "Europe/Moscow" in out and "T06:00:00Z" in out
    msg = await _last(db, ctx.room_id)
    md = msg.event_metadata
    assert md["action"] == "create" and md["type"] == "cron" and md["timezone"] == "Europe/Moscow"
    assert md["changes"] == {"cron": "0 9 * * 1-5", "input": {"brief": "daily"}}
    assert len(md["next_fires"]) == 5 and md["note"] == "Every weekday morning"
    # Nothing exists until the person presses Create.
    assert (await client.get(f"{base}/pipelines/{pid}/triggers")).json() == []

    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 200, res.text
    trig = res.json()
    assert trig["cron"] == "0 9 * * 1-5" and trig["timezone"] == "Europe/Moscow" and trig["enabled"]
    md = (await _message(db, msg.id)).event_metadata
    assert md["status"] == "saved" and md["saved_trigger_id"] == trig["id"]
    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 409 and res.json()["detail"]["code"] == "already_saved"

    out = await _tool("pipeline_triggers", ctx, pipeline="Ship")
    assert f"schedule {trig['id']} (on) cron '0 9 * * 1-5' in Europe/Moscow" in out
    assert '"brief": "daily"' in out
    assert "the person's time zone Europe/Moscow" in out
    assert "triggers: 1 schedule (1 on)" in await _tool("pipeline_list", ctx)

    # A change: turn it off. Only the changed field travels.
    out = await _tool("pipeline_trigger_propose", ctx, pipeline=pid, trigger_id=trig["id"], enabled=False)
    assert "card to change the schedule" in out
    msg = await _last(db, ctx.room_id)
    assert msg.event_metadata["changes"] == {"enabled": False}
    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 200 and res.json()["enabled"] is False
    assert res.json()["cron"] == "0 9 * * 1-5"

    # Nothing to change / unknown trigger.
    out = await _tool("pipeline_trigger_propose", ctx, pipeline=pid, trigger_id=trig["id"])
    assert "nothing to change" in out
    out = await _tool("pipeline_trigger_propose", ctx, pipeline=pid, trigger_id=pid)
    assert "no trigger" in out

    # Dismiss.
    await _tool("pipeline_trigger_propose", ctx, pipeline=pid, trigger_id=trig["id"], cron="0 10 * * *")
    msg = await _last(db, ctx.room_id)
    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/dismiss")
    assert res.status_code == 200 and res.json()["status"] == "dismissed"
    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 409
    row = await db.get(PipelineTrigger, UUID(trig["id"]))
    await db.refresh(row)
    assert row.config["cron"] == "0 9 * * 1-5"

    # ChatMaster's next turn learns what the buttons did, once.
    from app.core.pipelines.card_outcomes import take_card_outcomes

    _expire_messages(db)
    from datetime import datetime, timedelta, timezone

    future = datetime.now(timezone.utc) + timedelta(minutes=1)
    assert await take_card_outcomes(ctx.room_id, db, since=future) == ""  # pressed before the dialogue
    note = await take_card_outcomes(ctx.room_id, db)
    await db.commit()
    assert note.startswith("[Since your last reply the person acted on your cards:")
    assert "card to add a schedule of pipeline 'Ship': the person created it" in note
    assert "card to change the schedule of pipeline 'Ship': the person applied it" in note
    assert "pipeline_triggers shows the current state" in note
    assert "the person dismissed it; nothing changed." in note
    assert note.count("\n- ") == 3  # create, apply, dismiss
    _expire_messages(db)
    assert await take_card_outcomes(ctx.room_id, db) == ""

    # Tab changes reach the next turn too: the first turn records, later ones diff.
    from types import SimpleNamespace

    from app.core.pipelines.card_outcomes import SEEN_KEY, turn_note

    sess = SimpleNamespace(room_id=ctx.room_id, started_at=future, context_snapshot={})
    assert await turn_note(sess, db) == ""
    assert trig["id"] in sess.context_snapshot[SEEN_KEY]
    await db.commit()
    res = await client.patch(f"{base}/pipelines/{pid}/triggers/{trig['id']}", json={"enabled": True})
    assert res.status_code == 200, res.text
    await db.refresh(await db.get(PipelineTrigger, UUID(trig["id"])))
    note = await turn_note(sess, db)
    assert f"- schedule {trig['id']} of pipeline 'Ship' changed, now: on, cron '0 9 * * 1-5'" in note
    assert await turn_note(sess, db) == ""
    await db.commit()
    res = await client.delete(f"{base}/pipelines/{pid}/triggers/{trig['id']}")
    assert res.status_code in (200, 204), res.text
    assert f"- schedule {trig['id']} of pipeline 'Ship' was deleted." in await turn_note(sess, db)


async def test_rule_schedule_proposal(db, client):  # noqa: F811
    """E10: ChatMaster proposes a calendar rule; the card carries the normalized rule."""
    ctx = _ctx(db, client)
    base = client.room
    pid = await _pipeline(client)
    await _set_zone(db, ctx.room_id, "Europe/Moscow")

    out = await _tool("pipeline_trigger_propose", ctx, pipeline="Ship", type="cron",
                      cron="0 9 * * *", rule={"freq": "daily", "times": ["09:00"]}, input={"brief": "x"})
    assert "not both" in out
    out = await _tool("pipeline_trigger_propose", ctx, pipeline="Ship", type="cron",
                      rule={"freq": "weekly", "times": ["10:00"]}, input={"brief": "x"})
    assert out.startswith("Error") and "rule: weekdays" in out

    out = await _tool("pipeline_trigger_propose", ctx, pipeline="Ship", type="cron",
                      rule='{"freq": "weekly", "interval": 2, "weekdays": ["TU"], "times": ["10:00"]}',
                      input={"brief": "biweekly"})
    assert "rule 'every 2 weeks on TU at 10:00 from" in out and "Europe/Moscow" in out
    msg = await _last(db, ctx.room_id)
    md = msg.event_metadata
    assert md["cron"] is None and md["rule"]["interval"] == 2 and md["rule"]["start"]
    assert md["changes"]["rule"] == md["rule"] and "cron" not in md["changes"]
    assert all(t.endswith("T07:00:00Z") for t in md["next_fires"])

    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 200, res.text
    trig = res.json()
    assert trig["rule"] == md["rule"] and trig["cron"] is None and trig["timezone"] == "Europe/Moscow"

    out = await _tool("pipeline_triggers", ctx, pipeline="Ship")
    assert f"schedule {trig['id']} (on) rule 'every 2 weeks on TU at 10:00" in out

    # Turning it off keeps the rule.
    await _tool("pipeline_trigger_propose", ctx, pipeline=pid, trigger_id=trig["id"], enabled=False)
    msg = await _last(db, ctx.room_id)
    assert msg.event_metadata["changes"] == {"enabled": False}
    assert msg.event_metadata["rule_text"].startswith("every 2 weeks")
    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 200 and res.json()["rule"]["interval"] == 2


async def test_webhook_proposal_key_goes_to_the_person_only(db, client, dispatched):  # noqa: F811
    ctx = _ctx(db, client)
    base = client.room
    pid = await _pipeline(client)

    out = await _tool("pipeline_trigger_propose", ctx, pipeline="Ship", type="webhook",
                      filters=[{"path": "action", "op": "regex", "value": "("}])
    assert out.startswith("Error") and "does not compile" in out
    out = await _tool("pipeline_trigger_propose", ctx, pipeline="Ship", type="webhook")
    assert out.startswith("Error") and "brief" in out  # no input_map: the fixed input must fit

    out = await _tool("pipeline_trigger_propose", ctx, pipeline="Ship", type="webhook",
                      filters='[{"path": "$headers.X-GitHub-Event", "op": "eq", "value": "push"}]',
                      input_map={"brief": "head_commit.message"},
                      idempotency_path="$headers.X-GitHub-Delivery", max_runs_per_hour=5)
    assert "card to add a webhook" in out and "lwh_" not in out
    msg = await _last(db, ctx.room_id)
    md = msg.event_metadata
    assert md["type"] == "webhook" and md["webhook"]["max_runs_per_hour"] == 5
    assert md["changes"]["input_map"] == {"brief": "head_commit.message"}

    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 200, res.text
    hook = res.json()
    secret = hook["secret"]
    assert secret.startswith("lwh_") and hook["idempotency_path"] == "$headers.X-GitHub-Delivery"
    # The key is in the person's response only: not in the card, not to ChatMaster.
    md = (await _message(db, msg.id)).event_metadata
    assert secret not in str(md)
    out = await _tool("pipeline_triggers", ctx, pipeline="Ship")
    assert f"webhook {hook['id']} (on) POST {hook['path']}" in out and secret not in out
    assert "delivery id at $headers.X-GitHub-Delivery" in out

    # It works.
    import json

    body = json.dumps({"head_commit": {"message": "fix"}}).encode()
    res = await client.post(hook["path"], content=body, headers={
        "Content-Type": "application/json", "X-Legion-Signature-256": wh.sign(secret, body),
        "X-GitHub-Event": "push", "X-GitHub-Delivery": "d1",
    })
    assert res.status_code == 202 and res.json()["created"], res.text

    # A change keeps the key.
    out = await _tool("pipeline_trigger_propose", ctx, pipeline="Ship", trigger_id=hook["id"],
                      max_runs_per_hour=9, cron="0 9 * * *")
    assert "a webhook has no schedule" in out
    await _tool("pipeline_trigger_propose", ctx, pipeline="Ship", trigger_id=hook["id"], max_runs_per_hour=9)
    msg = await _last(db, ctx.room_id)
    assert msg.event_metadata["changes"] == {"max_runs_per_hour": 9}
    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 200 and res.json()["max_runs_per_hour"] == 9 and "secret" not in res.json()
    assert res.json()["filters"][0]["value"] == "push"
