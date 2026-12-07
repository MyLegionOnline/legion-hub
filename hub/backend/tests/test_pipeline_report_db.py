"""Pipeline run report and chat card against PostgreSQL (internal design notes E5).

    DATABASE_URL=postgresql+asyncpg://.../legion_pipelines_test \
        pytest tests/test_pipeline_report_db.py
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.pipelines import report as preport
from app.core.pipelines import runs as engine
from app.models.message import Message
from app.models.pipeline import RUN_CANCELLED, RUN_PARTIAL, RUN_SUCCEEDED
from app.models.task import TaskState
from tests.test_pipeline_runs_db import (  # noqa: F401 — fixtures
    AGENT,
    _by,
    _finish_task,
    _pipeline,
    _room,
    _tasks,
    _tick,
    db,
    diamond_spec,
    dispatched,
    group_spec,
    needs_db,
)

pytestmark = [pytest.mark.db, needs_db, pytest.mark.asyncio]


@pytest.fixture
def frames(monkeypatch):
    """Capture the WebSocket frames the engine sends."""
    sent: list[dict] = []

    async def fake_broadcast(message, room_id, *a, **kw):
        sent.append(message)

    from app.websockets.manager import manager

    monkeypatch.setattr(manager, "broadcast", fake_broadcast)
    preport._LAST_SENT.clear()
    return sent


async def _session(db, task, agent_id, *, usd: str, tokens: int, minutes: int) -> None:
    from app.models.session.cm_agent_proxy import CmAgentProxySession

    start = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    db.add(CmAgentProxySession(
        room_id=task.room_id, task_id=task.id, agent_id=agent_id, side="agent",
        started_at=start, closed_at=start + timedelta(minutes=minutes),
        close_reason="task_done", cost_usd=Decimal(usd), tokens_in=tokens, tokens_out=0,
    ))
    await db.commit()


async def _finished_card(db, run) -> Message:
    rows = await db.execute(
        select(Message).where(Message.room_id == run.room_id,
                              Message.event_type == engine.PIPELINE_RUN_FINISHED)
    )
    cards = [m for m in rows.scalars().all()
             if (m.event_metadata or {}).get("pipeline_run_id") == str(run.id)]
    assert len(cards) == 1
    return cards[0]


async def test_succeeded_report_has_rows_costs_and_previews(db, dispatched, frames):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, group_spec("input.topics"), name="journal")
    run, _ = await engine.create_run(pdef, db, run_input={"topics": ["a", "b"]},
                                     trigger_type="manual", created_by=user_id)
    ws = [f for f in frames if f["type"] == "pipeline_run"]
    assert ws[0]["event_type"] == "PIPELINE_RUN_STARTED" and ws[0]["run"]["pipeline_name"] == "journal"
    big = {"text": "x" * 5000}
    for task in await _tasks(db, run):
        await _session(db, task, agent_id, usd="0.10", tokens=1000, minutes=2)
    # Every task completes (copies of the group's chain run in dependency order).
    for _ in range(4):
        for task in await _tasks(db, run):
            if task.state == TaskState.IN_PROGRESS:
                await _finish_task(db, task, output=big)
        run = await _tick(db, run)
    assert run.status == RUN_SUCCEEDED

    report = run.report
    assert report["schema"] == 1 and report["pipeline"] == "journal"
    assert report["status"] == RUN_SUCCEEDED and report["trigger"] == {"type": "manual", "by": str(user_id)}
    tasks = await _tasks(db, run)
    assert len(report["nodes"]) == len(tasks)
    assert report["failures"] == []
    assert report["counts"] == {"completed": len(tasks)}
    assert report["cost"]["tokens"] == 1000 * len(tasks)
    assert report["cost"]["usd"] == pytest.approx(0.10 * len(tasks))
    row = report["nodes"][0]
    assert row["cost_usd"] == pytest.approx(0.10) and row["duration_s"] == 120
    assert row["attempts"] == 1 and row["status"] == "completed"
    # R23: a preview of at most 2 KB, the full output stays on the task.
    assert row["output_truncated"] is True
    assert len(row["output_preview"].encode("utf-8")) <= preport.PREVIEW_MAX_BYTES
    copies = [r for r in report["nodes"] if r["group"] is not None]
    assert {r["item"] for r in copies} == {0, 1}

    card = await _finished_card(db, run)
    md = card.event_metadata
    assert md["pipeline_name"] == "journal" and md["status"] == RUN_SUCCEEDED
    assert md["cost_usd"] == pytest.approx(0.10 * len(tasks)) and md["failures"] == []
    assert md["node_count"] == len(tasks)
    ws = [f for f in frames if f["type"] == "pipeline_run"]
    assert ws[-1]["event_type"] == "PIPELINE_RUN_FINISHED"
    assert ws[-1]["run"]["status"] == RUN_SUCCEEDED


async def test_partial_report_names_the_failed_and_skipped_nodes(db, dispatched, frames):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, diamond_spec("all"), name="diamond")
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    tasks = await _tasks(db, run)
    await _finish_task(db, _by(tasks, "a"), state=TaskState.FAILED, stop_reason="provider_error")
    await _finish_task(db, _by(tasks, "b"), output={"ok": True})
    run = await _tick(db, run)
    assert run.status == RUN_PARTIAL

    report = run.report
    by_key = {r["key"]: r for r in report["nodes"]}
    assert [r["key"] for r in report["nodes"]] == ["a", "b", "c"]  # spec order
    assert by_key["a"]["status"] == "failed" and by_key["a"]["reason"] == "provider_error"
    assert by_key["b"]["output_preview"] == '{"ok":true}' and by_key["b"]["reason"] is None
    assert by_key["c"]["status"] == "skipped"
    assert {f["key"] for f in report["failures"]} == {"a", "c"}

    md = (await _finished_card(db, run)).event_metadata
    assert md["status"] == RUN_PARTIAL and md["failures_total"] == 2
    assert md["failures"][0]["key"] == "a"
    assert "a: failed (provider_error)" in (await _finished_card(db, run)).content


async def test_failed_group_without_tasks_is_in_the_report(db, dispatched, frames):
    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, group_spec("nodes.outline.output.topics"))
    run, _ = await engine.create_run(pdef, db, run_input={}, trigger_type="manual")
    await _finish_task(db, (await _tasks(db, run))[0], output={"topics": list("abcd")})
    run = await _tick(db, run)
    assert run.status == RUN_PARTIAL
    rows = {r["key"]: r for r in run.report["nodes"]}
    assert list(rows) == ["outline", "article", "publish"]
    assert rows["article"]["task_id"] is None and rows["article"]["status"] == "failed"
    assert "max_items" in rows["article"]["reason"]
    assert rows["publish"]["status"] == "skipped"
    assert {f["key"] for f in run.report["failures"]} == {"article", "publish"}


async def test_cancelled_queued_run_gets_a_report(db, dispatched, frames):
    room_id, user_id, agent_id = await _room(db)
    spec = {"roles": {"dev": {}}, "nodes": [{**AGENT, "key": "a", "prompt": "a"}]}
    first, _ = await engine.create_run(await _pipeline(db, room_id, agent_id, spec), db,
                                       run_input={}, trigger_type="manual")
    second, _ = await engine.create_run(await _pipeline(db, room_id, agent_id, spec, name="q"), db,
                                        run_input={}, trigger_type="manual")
    queued = [f for f in frames if f["type"] == "pipeline_run" and f["event_type"] == "PIPELINE_RUN_UPDATED"]
    assert queued and queued[-1]["run"]["status"] == "queued"
    second = await engine.cancel_run(second, db)
    assert second.status == RUN_CANCELLED
    assert second.report["nodes"] == [] and second.report["duration_s"] is None
    assert first.status != RUN_CANCELLED


async def test_updated_frames_only_on_change(db, dispatched, frames):
    room_id, user_id, agent_id = await _room(db)
    spec = {"roles": {"dev": {}}, "nodes": [{**AGENT, "key": "a", "prompt": "a"}]}
    run, _ = await engine.create_run(await _pipeline(db, room_id, agent_id, spec), db,
                                     run_input={}, trigger_type="manual")
    await _tick(db, run)
    n = len(frames)
    await _tick(db, run)
    await _tick(db, run)
    assert len(frames) == n  # nothing changed — no new frame
    await _finish_task(db, _by(await _tasks(db, run), "a"))
    await _tick(db, run)
    assert [f for f in frames if f["type"] == "pipeline_run"][-1]["event_type"] == "PIPELINE_RUN_FINISHED"


async def test_approval_card_names_the_pipeline(db, dispatched, frames):
    from tests.test_pipeline_runs_db import linear_spec

    room_id, user_id, agent_id = await _room(db)
    pdef = await _pipeline(db, room_id, agent_id, linear_spec(), name="site")
    run, _ = await engine.create_run(pdef, db, run_input={"brief": "x"}, trigger_type="manual")
    ok = _by(await _tasks(db, run), "ok")
    assert ok.checkpoint_payload["pipeline_name"] == "site"
