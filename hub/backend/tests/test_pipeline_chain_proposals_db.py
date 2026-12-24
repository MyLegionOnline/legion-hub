"""ChatMaster and chain triggers: pipeline_triggers, pipeline_trigger_propose
with type pipeline_finished, and the card's save through the API
(internal design notes E3).

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_chain_proposals_db.py
"""

from __future__ import annotations

from app.core.pipelines.card_outcomes import room_trigger_states
from tests.test_pipeline_api_db import client  # noqa: F401 — fixture
from tests.test_pipeline_chain_api_db import OPEN_SPEC, STRICT_SPEC, _chain, _make
from tests.test_pipeline_cm_tools_db import _ctx, _message, _tool
from tests.test_pipeline_runs_db import db, dispatched  # noqa: F401 — fixtures
from tests.test_pipeline_runs_db import pytestmark  # noqa: F401 — db marks
from tests.test_pipeline_trigger_proposals_db import _last


async def _propose(ctx, **args) -> str:
    return await _tool("pipeline_trigger_propose", ctx, **args)


async def test_chain_proposal_checks_like_the_api(db, client):  # noqa: F811
    ctx = _ctx(db, client)
    await _make(client, "Site check")
    await _make(client, "Record", STRICT_SPEC)
    await _make(client, "Daily", OPEN_SPEC)

    for args, fragment in (
        ({}, "source_pipeline: the pipeline"),
        ({"source_pipeline": "Nope"}, "another pipeline in this room"),
        ({"source_pipeline": "Record"}, "cannot run after itself"),
        ({"source_pipeline": "Site check", "statuses": ["skipped"]}, "statuses:"),
        ({"source_pipeline": "Site check", "input_map": {"problems": "check.problems"}},
         "starts with 'run' or 'outputs'"),
        ({"source_pipeline": "Site check"}, "problems"),  # no input_map: the fixed input must fit
        ({"source_pipeline": "Site check", "cron": "0 9 * * *"}, "has no cron"),
        ({"source_pipeline": "Site check", "auth": "token"}, "has no auth"),
    ):
        out = await _propose(ctx, pipeline="Record", type="pipeline_finished", **args)
        assert out.startswith("Error: nothing was proposed") and fragment in out, (args, out)
    # Chain fields on another type.
    out = await _propose(ctx, pipeline="Daily", type="cron", cron="0 9 * * *", source_pipeline="Site check")
    assert out.startswith("Error") and "only a pipeline_finished trigger" in out
    assert await _last(db, ctx.room_id) is None


async def test_chain_proposal_save_list_change(db, client):  # noqa: F811
    ctx = _ctx(db, client)
    base = client.room
    a = await _make(client, "Site check")
    b = await _make(client, "Record", STRICT_SPEC)

    out = await _propose(ctx, pipeline="Record", type="pipeline_finished", source_pipeline="site check",
                         statuses='["partial", "succeeded"]',
                         filters=[{"path": "outputs.check.ok", "op": "eq", "value": False}],
                         input_map={"problems": "outputs.check.problems"},
                         note="Record failed checks")
    assert "card to add a chain trigger of 'Record'" in out, out
    assert "after 'Site check' ends succeeded/partial" in out and "paid work" in out
    msg = await _last(db, ctx.room_id)
    md = msg.event_metadata
    assert md["type"] == "pipeline_finished" and md["action"] == "create"
    assert md["changes"] == {
        "source_pipeline_id": a, "statuses": ["succeeded", "partial"],
        "filters": [{"path": "outputs.check.ok", "op": "eq", "value": False}],
        "input_map": {"problems": "outputs.check.problems"},
    }
    assert md["chain"]["source_pipeline_name"] == "Site check"
    assert (await client.get(f"{base}/pipelines/{b}/triggers")).json() == []

    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 200, res.text
    trig = res.json()
    assert trig["type"] == "pipeline_finished" and trig["source_pipeline"]["name"] == "Site check"
    assert trig["statuses"] == ["succeeded", "partial"] and trig["enabled"] is True
    assert (await _message(db, msg.id)).event_metadata["saved_trigger_id"] == trig["id"]

    out = await _tool("pipeline_triggers", ctx, pipeline="Record")
    assert f"chain trigger {trig['id']} (on) after 'Site check' ends succeeded/partial" in out, out
    assert 'input_map: {"problems": "outputs.check.problems"}' in out
    out = await _tool("pipeline_triggers", ctx, pipeline="Site check")
    assert "no schedules, webhooks or chain triggers" in out
    assert "When it ends it starts: 'Record' on succeeded/partial (on)" in out
    assert "1 chain trigger (1 on)" in await _tool("pipeline_list", ctx)
    states = await room_trigger_states(ctx.room_id, db)
    assert "after 'Site check' ends succeeded/partial" in states[trig["id"]]["d"]

    # The way back would close a loop: refused before any card.
    out = await _propose(ctx, pipeline="Site check", type="pipeline_finished", source_pipeline="Record")
    assert "trigger would form a loop: Record → Site check → Record" in out, out

    # A change: only the changed fields travel; the same source is no change.
    out = await _propose(ctx, pipeline="Record", trigger_id=trig["id"], source_pipeline="Site check")
    assert out.startswith("Error") and "nothing to change" in out
    out = await _propose(ctx, pipeline="Record", trigger_id=trig["id"], enabled=False, max_runs_per_hour=5)
    assert "card to change the chain trigger" in out
    msg = await _last(db, ctx.room_id)
    assert msg.event_metadata["changes"] == {"enabled": False, "max_runs_per_hour": 5}
    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 200, res.text
    assert res.json()["enabled"] is False and res.json()["max_runs_per_hour"] == 5
    assert res.json()["input_map"] == {"problems": "outputs.check.problems"}
    assert "(off)" in await _tool("pipeline_triggers", ctx, pipeline="Record")


async def test_chain_card_saved_after_a_loop_appeared_is_refused(db, client):  # noqa: F811
    ctx = _ctx(db, client)
    base = client.room
    b = await _make(client, "B")
    c = await _make(client, "C")

    out = await _propose(ctx, pipeline="C", type="pipeline_finished", source_pipeline="B")
    assert "card to add a chain trigger" in out, out
    msg = await _last(db, ctx.room_id)
    # Meanwhile the Triggers tab links B after C: the card would now close a loop.
    res = await _chain(client, b, c)
    assert res.status_code == 201, res.text

    res = await client.post(f"{base}/pipelines/trigger-proposals/{msg.id}/save")
    assert res.status_code == 422, res.text
    assert "trigger would form a loop" in res.json()["detail"]["errors"][0]
    assert (await _message(db, msg.id)).event_metadata["status"] == "pending"
