"""Chain triggers in the pipelines API against PostgreSQL
(internal design notes E2).

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_chain_api_db.py
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select

from app.core.pipelines import chain
from app.models.pipeline import (
    RUN_SUCCEEDED,
    TRIGGER_MANUAL,
    PipelineRun,
    PipelineTrigger,
    PipelineVersion,
)
from tests.test_pipeline_api_db import client  # noqa: F401 — fixture
from tests.test_pipeline_runs_db import _pipeline, _room, db, dispatched  # noqa: F401
from tests.test_pipeline_runs_db import pytestmark  # noqa: F401 — db marks

UTC = timezone.utc

OPEN_SPEC = {
    "roles": {"dev": {}},
    "nodes": [{"key": "note", "type": "agent", "role": "dev", "prompt": "Note it"}],
}

STRICT_SPEC = {
    "input_schema": {"type": "object", "required": ["problems"],
                     "properties": {"problems": {"type": "array"}}},
    "roles": {"dev": {}},
    "nodes": [{"key": "note", "type": "agent", "role": "dev", "prompt": "Note {{input.problems}}"}],
}


async def _make(client, name, spec=OPEN_SPEC) -> str:
    res = await client.post(f"{client.room}/pipelines", json={
        "name": name, "spec": spec, "roles": {"dev": client.agent_id},
    })
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def _chain(client, target, source, **fields):
    return await client.post(f"{client.room}/pipelines/{target}/triggers", json={
        "type": "pipeline_finished", "source_pipeline_id": source, **fields,
    })


async def test_chain_trigger_create_list_and_downstream(client, db):  # noqa: F811
    a = await _make(client, "Site check")
    b = await _make(client, "Report")

    res = await _chain(client, b, a, statuses=["partial", "succeeded"],
                       filters=[{"path": "outputs.check.ok", "op": "eq", "value": False}],
                       input_map={"problems": "outputs.check.problems"}, input={"channel": "ops"})
    assert res.status_code == 201, res.text
    out = res.json()
    assert out["type"] == "pipeline_finished" and out["enabled"] is True
    assert out["source_pipeline"] == {"id": a, "name": "Site check", "archived": False}
    assert out["statuses"] == ["succeeded", "partial"]
    assert out["max_runs_per_hour"] == chain.DEFAULT_MAX_RUNS_PER_HOUR
    assert out["input_map"] == {"problems": "outputs.check.problems"}
    assert out["last_event"] is None and out["last_error"] is None

    listed = (await client.get(f"{client.room}/pipelines/{b}/triggers")).json()
    assert [t["id"] for t in listed] == [out["id"]]
    assert listed[0]["source_pipeline"]["name"] == "Site check"

    # The source shows what runs after it, in the list and on its own page.
    src = (await client.get(f"{client.room}/pipelines/{a}")).json()
    assert src["downstream"] == [{"pipeline_id": b, "pipeline_name": "Report",
                                  "trigger_id": out["id"], "enabled": True,
                                  "statuses": ["succeeded", "partial"]}]
    pipelines = {p["id"]: p for p in (await client.get(f"{client.room}/pipelines")).json()}
    assert pipelines[a]["downstream"][0]["pipeline_id"] == b
    assert pipelines[b]["downstream"] == []


async def test_chain_trigger_validation(client, db):  # noqa: F811
    a = await _make(client, "Site check")
    b = await _make(client, "Report", STRICT_SPEC)

    # Not a pipeline of this room.
    other_room, _user, other_agent = await _room(db)
    foreign = await _pipeline(db, other_room, other_agent, OPEN_SPEC, name="Foreign")
    res = await _chain(client, b, str(foreign.id), input_map={"problems": "outputs.check.problems"})
    assert res.status_code == 422
    assert res.json()["detail"]["errors"] == ["source_pipeline_id: no such pipeline in this room"]

    # Itself.
    res = await _chain(client, b, b, input_map={"problems": "outputs.check.problems"})
    assert res.status_code == 422
    assert "cannot run after itself" in res.json()["detail"]["errors"][0]

    # Bad status, bad path, missing source.
    res = await _chain(client, b, a, statuses=["skipped"], input_map={"problems": "outputs.x.y"})
    assert res.status_code == 422 and res.json()["detail"]["errors"][0].startswith("statuses")
    res = await _chain(client, b, a, input_map={"problems": "payload.x"})
    assert res.status_code == 422 and "starts with 'run' or 'outputs'" in res.json()["detail"]["errors"][0]
    res = await client.post(f"{client.room}/pipelines/{b}/triggers", json={"type": "pipeline_finished"})
    assert res.status_code == 422

    # A schedule on a chain trigger.
    res = await _chain(client, b, a, cron="0 9 * * *", input_map={"problems": "outputs.check.problems"})
    assert res.status_code == 422

    # Without input_map the static input must fit B's input schema now.
    res = await _chain(client, b, a)
    assert res.status_code == 422 and res.json()["detail"]["message"] == "The run input is not valid"
    res = await _chain(client, b, a, input={"problems": []})
    assert res.status_code == 201, res.text

    # An archived source.
    c = await _make(client, "Old")
    assert (await client.delete(f"{client.room}/pipelines/{c}")).status_code == 204
    res = await _chain(client, b, c, input={"problems": []})
    assert res.status_code == 422


async def test_chain_trigger_loop_refused(client, db):  # noqa: F811
    a = await _make(client, "A")
    b = await _make(client, "B")
    c = await _make(client, "C")
    assert (await _chain(client, b, a)).status_code == 201        # A → B
    res = await _chain(client, c, b, enabled=False)                # B → C (off still counts)
    assert res.status_code == 201
    bc = res.json()["id"]

    res = await _chain(client, a, c)                               # C → A closes A → B → C → A
    assert res.status_code == 422
    detail = res.json()["detail"]
    assert detail["errors"] == ["trigger would form a loop: C → A → B → C"]
    assert detail["loop"] == [c, a, b, c]

    res = await _chain(client, a, b)                               # B → A closes A → B → A
    assert res.status_code == 422
    assert res.json()["detail"]["errors"] == ["trigger would form a loop: B → A → B"]

    # Retargeting B → C to A → C is fine (A → B, A → C) …
    res = await client.patch(f"{client.room}/pipelines/{c}/triggers/{bc}",
                             json={"source_pipeline_id": a})
    assert res.status_code == 200, res.text
    assert res.json()["source_pipeline"]["name"] == "A"
    # … and now C → B is no loop either.
    assert (await _chain(client, b, c)).status_code == 201
    # But C → A is.
    res = await _chain(client, a, c)
    assert res.status_code == 422


async def test_chain_trigger_update_and_enable(client, db):  # noqa: F811
    a = await _make(client, "Site check")
    a2 = await _make(client, "Other check")
    b = await _make(client, "Report")
    tid = (await _chain(client, b, a)).json()["id"]
    path = f"{client.room}/pipelines/{b}/triggers/{tid}"

    res = await client.patch(path, json={"statuses": ["failed"], "max_runs_per_hour": 5})
    assert res.status_code == 200, res.text
    assert res.json()["statuses"] == ["failed"] and res.json()["max_runs_per_hour"] == 5
    assert res.json()["source_pipeline_id"] == a

    res = await client.patch(path, json={"statuses": ["nope"]})
    assert res.status_code == 422
    res = await client.patch(path, json={"cron": "0 9 * * *"})
    assert res.status_code == 422

    # Off, then on: the cursor moves to the moment it came back (R7).
    res = await client.patch(path, json={"enabled": False})
    assert res.status_code == 200 and res.json()["enabled"] is False
    before = datetime.now(UTC)
    res = await client.patch(path, json={"enabled": True})
    assert res.status_code == 200 and res.json()["enabled"] is True
    trig = (await db.execute(
        select(PipelineTrigger).where(PipelineTrigger.id == UUID(tid))
        .execution_options(populate_existing=True)
    )).scalars().first()
    after, after_run = chain.cursor_position(trig)
    assert after >= before - timedelta(seconds=1) and after_run is None

    # A new source starts from now as well.
    res = await client.patch(path, json={"source_pipeline_id": a2})
    assert res.status_code == 200 and res.json()["source_pipeline"]["name"] == "Other check"
    res = await client.patch(path, json={"source_pipeline_id": "not-a-uuid"})
    assert res.status_code == 422

    # Archiving the source keeps the trigger; it shows the source as archived.
    assert (await client.delete(f"{client.room}/pipelines/{a2}")).status_code == 204
    listed = (await client.get(f"{client.room}/pipelines/{b}/triggers")).json()
    assert listed[0]["source_pipeline"]["archived"] is True
    # Editing other fields still works with the archived source.
    res = await client.patch(path, json={"statuses": ["succeeded"]})
    assert res.status_code == 200, res.text

    assert (await client.delete(path)).status_code == 204
    assert (await client.get(f"{client.room}/pipelines/{b}/triggers")).json() == []


async def test_run_shows_its_source(client, db, dispatched):  # noqa: F811
    a = await _make(client, "Site check")
    b = await _make(client, "Report")
    tid = (await _chain(client, b, a)).json()["id"]

    version = (await db.execute(
        select(PipelineVersion).where(PipelineVersion.def_id == UUID(a))
    )).scalars().first()
    now = datetime.now(UTC) + timedelta(seconds=1)
    source = PipelineRun(
        def_id=UUID(a), version_id=version.id, room_id=UUID(client.room.rsplit("/", 1)[1]),
        status=RUN_SUCCEEDED, trigger_type=TRIGGER_MANUAL,
        queued_at=now - timedelta(seconds=5), started_at=now - timedelta(seconds=4),
        finished_at=now, state={"nodes": {}},
    )
    db.add(source)
    await db.commit()
    # Only this test's trigger may fire.
    await db.execute(
        PipelineTrigger.__table__.update()
        .where(PipelineTrigger.id != UUID(tid)).values(enabled=False)
    )
    await db.commit()
    assert await chain.fire_chain_triggers(db, now=now + timedelta(seconds=1)) >= 1

    runs = (await client.get(f"{client.room}/pipelines/{b}/runs")).json()
    assert len(runs) == 1
    src = runs[0]["source"]
    assert src["pipeline_id"] == a and src["pipeline_name"] == "Site check"
    assert src["run_id"] == str(source.id) and src["status"] == RUN_SUCCEEDED and src["depth"] == 1
    assert src["trigger_id"] == tid

    one = (await client.get(f"{client.room}/pipeline-runs/{runs[0]['id']}")).json()
    assert one["source"]["pipeline_name"] == "Site check"
    room_runs = (await client.get(f"{client.room}/pipeline-runs")).json()
    assert {r["id"]: r["source"] for r in room_runs}[str(source.id)] is None
