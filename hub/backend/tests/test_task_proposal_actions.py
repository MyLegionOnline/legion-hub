"""propose_task E2 pieces that need no database (internal design notes)."""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.task_proposal import (
    ProposalActionError,
    add_draft,
    find_draft,
    revision_request,
    store_drafts,
)
from app.models.task import TASK_ORIGIN_AGENT_PROPOSED, TASK_ORIGIN_CM_QUICK
from app.schemas.task_proposal import TaskProposalSpec


def _session(open_=True):
    return SimpleNamespace(id=uuid.uuid4(), context_snapshot={}, is_open=open_, agent_id=uuid.uuid4())


def _with_draft(session):
    spec = TaskProposalSpec(title="Fix it", problem="Broken.", acceptance_criteria=["Works"])
    drafts, draft, _ = add_draft([], spec, proposing_agent_id=session.agent_id,
                                 assignee_agent_id=session.agent_id)
    store_drafts(session, drafts)
    return draft


# ── revision request ───────────────────────────────────────────────────────


def test_revision_request_text_and_checks():
    session = _session()
    draft = _with_draft(session)
    found, text = revision_request(session, draft.proposal_id, "  Add logout too  ")
    assert found.proposal_id == draft.proposal_id
    assert text.startswith(f"[The user asked to revise task proposal {draft.proposal_id}]: Add logout too")
    assert f"replaces_proposal_id={draft.proposal_id}" in text

    with pytest.raises(ProposalActionError) as exc:
        revision_request(session, draft.proposal_id, "   ")
    assert exc.value.code == "empty_revision" and exc.value.status_code == 422
    with pytest.raises(ProposalActionError) as exc:
        revision_request(session, uuid.uuid4(), "x")
    assert exc.value.status_code == 404


def test_revision_request_refused_on_a_closed_dialogue():
    session = _session(open_=False)
    draft = _with_draft(session)
    with pytest.raises(ProposalActionError) as exc:
        revision_request(session, draft.proposal_id, "change it")
    assert exc.value.code == "dialogue_closed" and exc.value.status_code == 409


def test_find_draft_by_string_id():
    session = _session()
    draft = _with_draft(session)
    from app.core.task_proposal import load_drafts

    assert find_draft(load_drafts(session.context_snapshot), str(draft.proposal_id)).revision == 1


# ── archive section ───────────────────────────────────────────────────────


def test_archive_renders_approved_spec_section_with_demoted_headings():
    from app.core.plan_dialogue import _render_archive

    body = _render_archive(
        title="Fix it",
        header_id_label="Task",
        header_id="t1",
        session=SimpleNamespace(id="s1"),
        turns=[{"turn": 1, "role": "user", "content": "hello"}],
        attachments=[],
        digest="",
        pending_plan=None,
        attachments_dir="x",
        approved_spec="## Problem\n\nBroken.\n\n## Acceptance criteria\n\n- Works",
    )
    assert "## Approved task spec" in body
    assert "### Problem" in body and "### Acceptance criteria" in body
    assert body.index("## Approved task spec") < body.index("hello")


@pytest.mark.asyncio
async def test_archive_with_spec_is_written_without_a_journal(monkeypatch):
    import app.core.plan_dialogue as pd

    monkeypatch.setattr(pd, "journal_read", AsyncMock(return_value=[]))
    write = AsyncMock(return_value="path")
    monkeypatch.setattr(pd, "_write_archive", write)
    monkeypatch.setattr(pd, "_generate_digest", AsyncMock(return_value=""))
    session = SimpleNamespace(id="s1")
    assert await pd.archive_for_task("r", "t", session, None) is None
    assert await pd.archive_for_task("r", "t", session, None, approved_spec="## Problem\n\nX") == "path"
    assert "## Approved task spec" in write.await_args.args[3]


# ── R4: who coordinates ───────────────────────────────────────────────────


def _db_with_room_agents(agent_ids):
    db = MagicMock()
    result = MagicMock()
    result.all.return_value = [(a,) for a in agent_ids]
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.mark.asyncio
async def test_direct_room_proposed_task_is_coordinated_by_its_only_agent():
    from app.core.room_coordinator import direct_room_task_coordinator, effective_task_coordinator

    agent = uuid.uuid4()
    cm = uuid.uuid4()
    direct = SimpleNamespace(id=uuid.uuid4(), room_type="direct", coordinator_config={})
    group = SimpleNamespace(id=uuid.uuid4(), room_type="group", coordinator_config={"agent_id": str(cm)})
    proposed = SimpleNamespace(origin=TASK_ORIGIN_AGENT_PROPOSED)
    quick = SimpleNamespace(origin=TASK_ORIGIN_CM_QUICK)

    assert await direct_room_task_coordinator(direct, proposed, _db_with_room_agents([agent])) == agent
    # Narrow rule: other origins, group rooms, rooms without exactly one agent.
    assert await direct_room_task_coordinator(direct, quick, _db_with_room_agents([agent])) is None
    assert await direct_room_task_coordinator(group, proposed, _db_with_room_agents([agent])) is None
    assert await direct_room_task_coordinator(direct, proposed, _db_with_room_agents([])) is None
    assert await direct_room_task_coordinator(
        direct, proposed, _db_with_room_agents([agent, uuid.uuid4()])
    ) is None
    assert await effective_task_coordinator(group, proposed, _db_with_room_agents([agent])) == cm
    assert await effective_task_coordinator(direct, proposed, _db_with_room_agents([agent])) == agent


def test_review_side_of_a_self_reviewed_task_loses_task_create():
    from app.core.proxy_session import _is_self_review, _strip_self_review

    agent = uuid.uuid4()
    task = SimpleNamespace(origin=TASK_ORIGIN_AGENT_PROPOSED, assigned_agent_id=agent)
    assert _is_self_review(task, agent)
    assert not _is_self_review(task, uuid.uuid4())
    assert not _is_self_review(SimpleNamespace(origin=TASK_ORIGIN_CM_QUICK, assigned_agent_id=agent), agent)

    ant = [{"name": "task_create"}, {"name": "bash"}]
    oai = [{"type": "function", "function": {"name": "task_create"}}, {"type": "function", "function": {"name": "bash"}}]
    assert [s["name"] for s in _strip_self_review(ant, True)] == ["bash"]
    assert [s["function"]["name"] for s in _strip_self_review(oai, True)] == ["bash"]
    assert _strip_self_review(ant, False) is ant


@pytest.mark.asyncio
async def test_task_create_refused_on_self_review_side():
    from app.core.tools._task_create import _self_review_refusal

    agent = uuid.uuid4()
    task = SimpleNamespace(origin=TASK_ORIGIN_AGENT_PROPOSED, assigned_agent_id=agent)
    review = SimpleNamespace(side="chat_master", agent_id=agent)
    other_cm = SimpleNamespace(side="chat_master", agent_id=uuid.uuid4())

    def ctx(session):
        db = MagicMock()

        async def get(model, key):
            return task if model.__name__ == "Task" else session

        db.get = get
        return SimpleNamespace(task_id=uuid.uuid4(), session_id=uuid.uuid4(), db=db)

    assert "not available" in await _self_review_refusal(ctx(review))
    assert await _self_review_refusal(ctx(other_cm)) is None
    assert await _self_review_refusal(SimpleNamespace(task_id=None, session_id=None, db=None)) is None
