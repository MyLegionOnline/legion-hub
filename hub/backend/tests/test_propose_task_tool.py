"""propose_task tool and draft (internal design notes E1)."""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import task_proposal as tp
from app.core.task_proposal import (
    TOOL_NAME,
    ProposalRejected,
    add_draft,
    card_metadata,
    handle_propose_task,
    load_drafts,
    propose_task_tool,
    resolve_assignee,
)
from app.models.agent import Agent
from app.models.room import Room
from app.models.session.base import Session
from app.schemas.task_proposal import (
    MAX_APPROVED_PER_SESSION,
    MAX_PENDING_PER_SESSION,
    SNAPSHOT_KEY,
    TaskProposalSpec,
)


def _spec(title="Fix login refresh", **kw):
    data = {
        "title": title,
        "problem": "The session drops after a token refresh.",
        "acceptance_criteria": ["Refresh keeps the session"],
    }
    data.update(kw)
    return TaskProposalSpec(**data)


def _input(title="Fix login refresh", **kw):
    data = {
        "title": title,
        "problem": "The session drops after a token refresh.",
        "context": "auth/refresh.py",
        "acceptance_criteria": ["Refresh keeps the session"],
    }
    data.update(kw)
    return data


# ── schema ──────────────────────────────────────────────────────────────────


def test_direct_schema_has_no_assignee_and_group_schema_has_one():
    direct = propose_task_tool("direct", "anthropic")
    group = propose_task_tool("group", "anthropic")
    assert direct["name"] == group["name"] == TOOL_NAME
    assert "assignee" not in direct["input_schema"]["properties"]
    assert "assignee" in group["input_schema"]["properties"]
    assert direct["input_schema"]["required"] == ["title", "problem", "acceptance_criteria"]


def test_openai_wire_form():
    tool = propose_task_tool("group", "openai")
    assert tool["type"] == "function"
    assert tool["function"]["name"] == TOOL_NAME
    assert "assignee" in tool["function"]["parameters"]["properties"]


def test_description_says_what_the_tool_does_not_do():
    text = propose_task_tool("direct", "anthropic")["description"]
    assert "creates nothing" in text
    assert "dev" in text and "does not see" in text
    assert "'ok'" in text


# ── system-prompt hint (E4) ─────────────────────────────────────────────────


@pytest.mark.parametrize("mode", [None, ""])
def test_prompt_hint_is_empty_without_the_tool(mode):
    assert tp.prompt_hint(mode) == ""


def test_prompt_hint_names_the_tool_and_forbids_promising_the_task():
    direct = tp.prompt_hint("direct")
    assert TOOL_NAME in direct
    assert "do not fix it here" in direct
    assert "never say it was created" in direct
    # A direct room has one agent: no talk of assigning someone else.
    assert "assign" not in direct
    assert direct.isascii()


def test_group_prompt_hint_allows_another_assignee():
    group = tp.prompt_hint("group")
    assert group.startswith(tp.prompt_hint("direct"))
    assert "another agent" in group and "ChatMaster" in group


# ── assignee ────────────────────────────────────────────────────────────────


ME, OTHER, CM = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
ROSTER = [(ME, "coder"), (OTHER, "Backend-Dev"), (CM, "master")]


def test_direct_room_always_assigns_the_proposing_agent():
    assert resolve_assignee(
        "direct", "backend-dev", proposing_agent_id=ME, room_agents=ROSTER, chat_master_id=None
    ) == ME


def test_empty_assignee_is_the_proposing_agent():
    assert resolve_assignee(
        "group", None, proposing_agent_id=ME, room_agents=ROSTER, chat_master_id=CM
    ) == ME


def test_nickname_matches_case_and_at_insensitively():
    assert resolve_assignee(
        "group", "@backend-dev ", proposing_agent_id=ME, room_agents=ROSTER, chat_master_id=CM
    ) == OTHER
    assert resolve_assignee(
        "group", "CODER", proposing_agent_id=ME, room_agents=ROSTER, chat_master_id=CM
    ) == ME


def test_unknown_nickname_lists_room_agents_without_chatmaster():
    with pytest.raises(ProposalRejected) as exc:
        resolve_assignee(
            "group", "ghost", proposing_agent_id=ME, room_agents=ROSTER, chat_master_id=CM
        )
    text = str(exc.value)
    assert "@ghost is not an agent of this room" in text
    assert "@Backend-Dev" in text and "@master" not in text


def test_chatmaster_cannot_be_assignee():
    with pytest.raises(ProposalRejected, match="ChatMaster"):
        resolve_assignee(
            "group", "master", proposing_agent_id=ME, room_agents=ROSTER, chat_master_id=CM
        )


# ── drafts, limits, revisions ───────────────────────────────────────────────


def _add(drafts, spec):
    return add_draft(drafts, spec, proposing_agent_id=ME, assignee_agent_id=ME)


def test_revision_supersedes_the_old_draft():
    drafts, first, replaced = _add([], _spec())
    assert replaced is None and first.revision == 1
    drafts, second, replaced = _add(
        drafts, _spec(problem="Clearer problem.", replaces_proposal_id=first.proposal_id)
    )
    assert replaced is first
    assert first.status == "superseded" and first.superseded_by == second.proposal_id
    assert second.revision == 2 and second.status == "pending"
    assert len(drafts) == 2


def test_duplicate_title_is_refused():
    drafts, _, _ = _add([], _spec("Fix login refresh"))
    with pytest.raises(ProposalRejected, match="already exists"):
        _add(drafts, _spec("fix   LOGIN refresh!"))


def test_pending_limit():
    drafts = []
    for i in range(MAX_PENDING_PER_SESSION):
        drafts, _, _ = _add(drafts, _spec(f"Task {i}"))
    with pytest.raises(ProposalRejected, match="waiting for the user"):
        _add(drafts, _spec("One more"))


def test_approved_limit():
    drafts = []
    for i in range(MAX_APPROVED_PER_SESSION):
        drafts, draft, _ = _add(drafts, _spec(f"Task {i}"))
        draft.status = "approved"
    with pytest.raises(ProposalRejected, match="approved proposals"):
        _add(drafts, _spec("One more"))


def test_revising_a_decided_draft_is_refused():
    drafts, draft, _ = _add([], _spec())
    draft.status = "rejected"
    with pytest.raises(ProposalRejected, match="already rejected"):
        _add(drafts, _spec("Other", replaces_proposal_id=draft.proposal_id))


def test_drafts_round_trip_through_the_snapshot_and_skip_garbage():
    drafts, draft, _ = _add([], _spec())
    snap = {SNAPSHOT_KEY: [d.model_dump(mode="json") for d in drafts] + [{"bad": 1}]}
    loaded = load_drafts(snap)
    assert [d.proposal_id for d in loaded] == [draft.proposal_id]
    assert load_drafts(None) == []


def test_card_metadata_is_self_contained():
    drafts, first, _ = _add([], _spec(context="where"))
    _, second, replaced = _add(drafts, _spec(replaces_proposal_id=first.proposal_id))
    meta = card_metadata("s1", second, mode="group", assignee_nickname="coder", replaced=replaced)
    assert meta["kind"] == "task_proposal"
    assert meta["status"] == "pending" and meta["revision"] == 2
    assert meta["replaces_proposal_id"] == str(first.proposal_id)
    assert meta["spec"]["title"] == "Fix login refresh"
    assert "replaces_proposal_id" not in meta["spec"] and "assignee" not in meta["spec"]


# ── the handler ─────────────────────────────────────────────────────────────


class _DB:
    def __init__(self, *objs):
        self.objs = {(type(o), o.id): o for o in objs}
        self.add = MagicMock()
        self.flush = AsyncMock()

    async def get(self, cls, oid):
        return self.objs.get((cls, oid))


def _world(room_type="direct", kind="user_agent_p2", task_id=None, cm=None, snapshot=None):
    room = SimpleNamespace(
        id=uuid.uuid4(), room_type=room_type,
        coordinator_config={"agent_id": str(cm)} if cm else {},
    )
    agent = SimpleNamespace(id=ME, nickname="coder", owner_id=uuid.uuid4())
    session = SimpleNamespace(
        id=uuid.uuid4(), kind=kind, task_id=task_id, room_id=room.id,
        context_snapshot=snapshot if snapshot is not None else {"messages": [{"role": "user", "content": "hi"}]},
    )
    # _DB keys by the model class the handler asks for.
    db = _DB()
    db.objs = {(Session, session.id): session, (Room, room.id): room, (Agent, agent.id): agent}
    return db, session, room, agent


async def _call(db, session, tool_input, emit=None):
    emit = emit or AsyncMock()
    with (
        patch("app.core.events.emit_event", emit),
        patch("app.core.connector_direct.is_direct_connector", return_value=False),
        patch.object(tp, "_room_agents", AsyncMock(return_value=ROSTER)),
    ):
        text, is_error = await handle_propose_task(
            session_id=session.id, agent_id=ME, tool_input=tool_input, db=db
        )
    return text, is_error, emit


@pytest.mark.asyncio
async def test_handler_saves_a_draft_and_emits_the_card():
    db, session, room, _ = _world()
    text, is_error, emit = await _call(db, session, _input(assignee="backend-dev"))
    assert not is_error
    assert "saved and shown to the user as a card" in text and "assignee: you" in text
    stored = session.context_snapshot[SNAPSHOT_KEY]
    assert len(stored) == 1 and stored[0]["status"] == "pending"
    # direct room: assignee ignored (R2)
    assert stored[0]["assignee_agent_id"] == str(ME)
    # the dialogue history is untouched
    assert session.context_snapshot["messages"] == [{"role": "user", "content": "hi"}]
    kwargs = emit.await_args.kwargs
    assert kwargs["event_type"] == "TASK_PROPOSED"
    assert kwargs["room_id"] == room.id and kwargs["sender_agent_id"] == ME
    assert kwargs["metadata"]["kind"] == "task_proposal"
    assert kwargs["metadata"]["mode"] == "direct"
    assert kwargs["metadata"]["proposal_id"] == stored[0]["proposal_id"]


@pytest.mark.asyncio
async def test_handler_assigns_another_agent_in_a_group_room():
    db, session, _, _ = _world(room_type="group", cm=CM)
    text, is_error, emit = await _call(db, session, _input(assignee="@Backend-Dev"))
    assert not is_error and "assignee: @Backend-Dev" in text
    assert session.context_snapshot[SNAPSHOT_KEY][0]["assignee_agent_id"] == str(OTHER)
    assert emit.await_args.kwargs["metadata"]["assignee_nickname"] == "Backend-Dev"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_input, fragment",
    [
        ({"title": "x"}, "problem"),
        (_input(acceptance_criteria=[]), "acceptance_criteria"),
        (_input(assignee="ghost"), "not an agent of this room"),
        (_input(assignee="master"), "ChatMaster"),
        ("not a dict", "title"),
    ],
)
async def test_handler_refuses_a_bad_call_without_saving(tool_input, fragment):
    db, session, _, _ = _world(room_type="group", cm=CM)
    text, is_error, emit = await _call(db, session, tool_input)
    assert is_error
    assert text.startswith("Error: propose_task was rejected:") and fragment in text
    assert SNAPSHOT_KEY not in session.context_snapshot
    emit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "world",
    [
        {"kind": "user_agent_p1"},
        {"kind": "user_cm_p2"},
        {"task_id": uuid.uuid4()},
        {"room_type": "personal"},
    ],
)
async def test_handler_refuses_outside_r1(world):
    db, session, _, _ = _world(**world)
    text, is_error, emit = await _call(db, session, _input())
    assert is_error and "not available in this dialogue" in text
    emit.assert_not_awaited()


@pytest.mark.asyncio
async def test_handler_revision_and_duplicate():
    db, session, _, _ = _world()
    _, _, emit = await _call(db, session, _input())
    first_id = session.context_snapshot[SNAPSHOT_KEY][0]["proposal_id"]
    text, is_error, _ = await _call(db, session, _input())
    assert is_error and "already exists" in text
    text, is_error, emit = await _call(
        db, session, _input(problem="Better.", replaces_proposal_id=first_id)
    )
    assert not is_error and "(revision 2)" in text
    stored = session.context_snapshot[SNAPSHOT_KEY]
    assert [d["status"] for d in stored] == ["superseded", "pending"]
    assert emit.await_args.kwargs["metadata"]["replaces_proposal_id"] == first_id


# ── availability in a dialogue turn ─────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind, room_type, task_id, connector, expected",
    [
        ("user_agent_p2", "direct", None, False, "direct"),
        ("user_agent_p2", "group", None, False, "group"),
        ("user_agent_p2", "direct", None, True, None),
        ("user_agent_p2", "group", "bound", False, None),
        ("user_agent_p1", "direct", None, False, None),
        ("user_cm_p1", "group", None, False, None),
        ("user_cm_p2", "group", None, False, None),
    ],
)
async def test_turn_mode(kind, room_type, task_id, connector, expected):
    from app.core.user_sessions import _propose_task_mode_for

    db, session, _, _ = _world(
        room_type=room_type, kind=kind, task_id=uuid.uuid4() if task_id else None
    )
    with patch("app.core.connector_direct.is_direct_connector", return_value=connector):
        assert await _propose_task_mode_for(session, ME, db) == expected


@pytest.mark.asyncio
async def test_turn_mode_survives_a_lookup_failure():
    from app.core.user_sessions import _propose_task_mode_for

    db, session, _, _ = _world()
    db.get = AsyncMock(side_effect=RuntimeError("db down"))
    assert await _propose_task_mode_for(session, ME, db) is None


# ── the workspace loop: the call does not end the turn ──────────────────────


def _resp(payload):
    resp = MagicMock()
    resp.status_code = 200
    resp.text = ""
    resp.raise_for_status = MagicMock()
    resp.json.return_value = payload
    return resp


_PROPOSE = {
    "usage": {"input_tokens": 10, "output_tokens": 5},
    "stop_reason": "tool_use",
    "content": [
        {"type": "text", "text": "This is a separate bug."},
        {"type": "tool_use", "id": "t1", "name": TOOL_NAME, "input": _input()},
    ],
}
_END = {
    "usage": {"input_tokens": 10, "output_tokens": 5},
    "stop_reason": "end_turn",
    "content": [{"type": "text", "text": "I proposed a task; back to the main work."}],
}


def _loop_db():
    db = AsyncMock()
    db.add = MagicMock()
    res = MagicMock()
    res.scalars.return_value.first.return_value = None
    res.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=res)
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, offered", [("direct", True), (None, False)])
async def test_ws_loop_runs_propose_task_inline_and_continues(mode, offered):
    from app.core.user_sessions import _call_with_ws_loop

    client = MagicMock()
    client.post = AsyncMock(side_effect=[_resp(_PROPOSE), _resp(_END)])
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    handler = AsyncMock(return_value=("Proposal X is saved and shown to the user as a card", False))
    with (
        patch("app.core.user_sessions.httpx.AsyncClient", return_value=ctx),
        patch("app.core.user_sessions.uses_cumulative_limit", return_value=False),
        patch("app.core.user_sessions.emit_event", new_callable=AsyncMock),
        patch("app.core.user_sessions.handle_propose_task", handler),
    ):
        result = await _call_with_ws_loop(
            {"provider": "anthropic", "model": "m", "api_key": "k"},
            "SYS",
            [{"role": "user", "content": "fix the page"}],
            "user_agent_p2",
            uuid.uuid4(), uuid.uuid4(), ME, _loop_db(),
            ant_ws_tools=[{"name": "bash", "description": "d", "input_schema": {"type": "object"}}],
            oai_ws_tools=[],
            propose_task_mode=mode,
        )
    first_tools = [t["name"] for t in client.post.call_args_list[0].kwargs["json"]["tools"]]
    assert (TOOL_NAME in first_tools) is offered
    # Never a session-ending tool: the loop asks the model again.
    assert result.tool_input is None and result.tool_name is None
    assert result.text == "I proposed a task; back to the main work."
    second = client.post.call_args_list[1].kwargs["json"]["messages"][-1]["content"][0]
    assert second["type"] == "tool_result" and second["tool_use_id"] == "t1"
    if offered:
        handler.assert_awaited_once()
        assert "shown to the user as a card" in second["content"]
        assert "is_error" not in second
        assert any(TOOL_NAME in str(n.get("content")) for n in result.tool_notes)
    else:
        handler.assert_not_awaited()
        assert second.get("is_error") is True
