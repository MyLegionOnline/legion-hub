"""propose_task contract (internal design notes E0)."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.task_proposal import propose_task_mode
from app.models.room import RoomType
from app.models.task import TASK_ORIGIN_AGENT_PROPOSED
from app.schemas.task_proposal import (
    MAX_APPROVED_PER_SESSION,
    MAX_PENDING_PER_SESSION,
    TaskProposalDraft,
    TaskProposalSpec,
    limit_error,
    normalize_title,
    render_task_description,
)


def _spec(title="Fix login refresh", **kw):
    data = {
        "title": title,
        "problem": "The session drops after a token refresh.",
        "acceptance_criteria": ["Refresh keeps the session"],
    }
    data.update(kw)
    return TaskProposalSpec(**data)


def _draft(spec=None, status="pending"):
    return TaskProposalDraft(
        spec=spec or _spec(),
        status=status,
        proposed_by_agent_id=uuid4(),
        assignee_agent_id=uuid4(),
    )


# ── spec ─────────────────────────────────────────────────────────────────────

def test_origin_value():
    assert TASK_ORIGIN_AGENT_PROPOSED == "agent_proposed"


def test_spec_cleans_input():
    spec = _spec(
        title="  Fix it  ",
        assignee=" @backend-dev ",
        acceptance_criteria="- first\n2. second\n\n* third",
        unknown_key="ignored",
    )
    assert spec.title == "Fix it"
    assert spec.assignee == "backend-dev"
    assert spec.acceptance_criteria == ["first", "second", "third"]


def test_spec_empty_assignee_means_self():
    assert _spec(assignee="@").assignee is None
    assert _spec().assignee is None


@pytest.mark.parametrize(
    "override",
    [
        {"title": "   "},
        {"problem": ""},
        {"acceptance_criteria": []},
        {"acceptance_criteria": ["   "]},
        {"acceptance_criteria": ["x" * 601]},
        {"title": "x" * 161},
    ],
)
def test_spec_rejects_bad_input(override):
    with pytest.raises(ValidationError):
        _spec(**override)


def test_render_description():
    text = render_task_description(_spec(context="See auth/refresh.py"))
    assert text.index("## Problem") < text.index("## Context") < text.index("## Acceptance criteria")
    assert "- Refresh keeps the session" in text
    assert "## Context" not in render_task_description(_spec())


# ── limits ───────────────────────────────────────────────────────────────────

def test_normalize_title():
    assert normalize_title("Fix: Login  refresh!") == normalize_title("fix login refresh")


def test_first_proposal_allowed():
    assert limit_error([], _spec()) is None


def test_duplicate_title_rejected():
    err = limit_error([_draft(_spec("Fix: login refresh"))], _spec("fix login refresh"))
    assert err and "already exists" in err


def test_rejected_title_may_be_reused():
    assert limit_error([_draft(status="rejected")], _spec()) is None


def test_revision_of_pending_draft():
    old = _draft()
    assert limit_error([old], _spec(replaces_proposal_id=old.proposal_id)) is None


def test_revision_of_decided_or_unknown_draft():
    old = _draft(status="approved")
    assert "already approved" in limit_error([old], _spec("Other", replaces_proposal_id=old.proposal_id))
    assert "does not exist" in limit_error([], _spec(replaces_proposal_id=uuid4()))


def test_pending_limit():
    drafts = [_draft(_spec(f"Task {i}")) for i in range(MAX_PENDING_PER_SESSION)]
    assert "waiting for the user" in limit_error(drafts, _spec("One more"))
    # A revision replaces a pending draft and does not count.
    assert limit_error(drafts, _spec("Task 0 v2", replaces_proposal_id=drafts[0].proposal_id)) is None


def test_approved_limit():
    drafts = [_draft(_spec(f"Task {i}"), status="approved") for i in range(MAX_APPROVED_PER_SESSION)]
    assert "approved proposals" in limit_error(drafts, _spec("One more"))


# ── availability (R1) ────────────────────────────────────────────────────────

def _room(room_type):
    return SimpleNamespace(room_type=room_type)


def _agent(connector=False):
    return SimpleNamespace(
        executor="connector" if connector else "llm",
        connector_id=uuid4() if connector else None,
    )


def _session(kind="user_agent_p2", task_id=None):
    return SimpleNamespace(kind=kind, task_id=task_id)


def test_mode_direct_room_hub_model():
    assert propose_task_mode(_session(), _room(RoomType.direct), _agent()) == "direct"


def test_mode_direct_room_connector_excluded():
    assert propose_task_mode(_session(), _room(RoomType.direct), _agent(connector=True)) is None


def test_mode_group_room_unbound_dialogue():
    assert propose_task_mode(_session(), _room(RoomType.group), _agent()) == "group"


def test_mode_bound_dialogue_excluded():
    assert propose_task_mode(_session(task_id=uuid4()), _room(RoomType.group), _agent()) is None


@pytest.mark.parametrize(
    "kind", ["user_agent_p1", "user_cm_p1", "user_cm_p2", "cm_agent_proxy", "cm_self_plan"]
)
def test_mode_other_sessions_excluded(kind):
    assert propose_task_mode(_session(kind=kind), _room(RoomType.direct), _agent()) is None
    assert propose_task_mode(_session(kind=kind), _room(RoomType.group), _agent()) is None


def test_mode_missing_rows():
    assert propose_task_mode(None, _room(RoomType.group), _agent()) is None
    assert propose_task_mode(_session(), None, _agent()) is None
    assert propose_task_mode(_session(), _room(RoomType.group), None) is None
