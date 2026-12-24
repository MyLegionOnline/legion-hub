"""Contract of ``propose_task``: the spec an agent proposes and its stored draft.

internal design notes. The agent fills
:class:`TaskProposalSpec` through the tool; the server keeps every revision as
a :class:`TaskProposalDraft` in ``session.context_snapshot["task_proposals"]``
and creates a task only when the user approves the card. Checks that need the
board (assignee nickname, room membership) live in the tool, not here, so this
module has no database dependency.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterable, Literal, Optional
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

TITLE_MAX = 160
PROBLEM_MAX = 8_000
CONTEXT_MAX = 16_000
CRITERION_MAX = 600
CRITERIA_MAX = 15

# Owner's default O2: at most this many approved proposals and this many
# undecided drafts per dialogue — weak models otherwise stamp out duplicates.
MAX_APPROVED_PER_SESSION = 3
MAX_PENDING_PER_SESSION = 3

ProposalStatus = Literal["pending", "approved", "rejected", "superseded"]

SNAPSHOT_KEY = "task_proposals"


def _clean(value: object) -> str:
    return str(value or "").strip()


class TaskProposalSpec(BaseModel):
    """What the agent sends: a self-contained spec of the separate task."""

    # Models add stray keys; they carry nothing the card needs.
    model_config = ConfigDict(extra="ignore")

    title: str = Field(min_length=1, max_length=TITLE_MAX)
    problem: str = Field(min_length=1, max_length=PROBLEM_MAX)
    context: str = Field(default="", max_length=CONTEXT_MAX)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=CRITERIA_MAX)
    # Nickname of a room agent, "@" optional; empty = the proposing agent.
    assignee: Optional[str] = None
    replaces_proposal_id: Optional[UUID] = None

    @field_validator("title", "problem", "context", mode="before")
    @classmethod
    def _strip(cls, value: object) -> str:
        return _clean(value)

    @field_validator("acceptance_criteria", mode="before")
    @classmethod
    def _criteria(cls, value: object) -> list[str]:
        if isinstance(value, str):
            value = [line for line in value.splitlines()]
        if not isinstance(value, list):
            raise ValueError("acceptance_criteria must be a list of strings")
        items = [re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", _clean(v)) for v in value]
        items = [v for v in items if v]
        for item in items:
            if len(item) > CRITERION_MAX:
                raise ValueError(f"an acceptance criterion is longer than {CRITERION_MAX} characters")
        return items

    @field_validator("assignee", mode="before")
    @classmethod
    def _assignee(cls, value: object) -> Optional[str]:
        nick = _clean(value).lstrip("@").strip()
        return nick or None


class TaskProposalDraft(BaseModel):
    """One revision of a proposal as the server stores it."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: UUID = Field(default_factory=uuid4)
    revision: int = 1
    status: ProposalStatus = "pending"
    spec: TaskProposalSpec
    proposed_by_agent_id: UUID
    assignee_agent_id: UUID
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    decided_at: Optional[datetime] = None
    superseded_by: Optional[UUID] = None
    task_id: Optional[UUID] = None
    # Approval outcome (E2): the task exists, but its first dispatch was refused
    # with this TaskDispatchPreflightError code; None = scheduled or queued.
    dispatch_error: Optional[str] = None


def normalize_title(title: str) -> str:
    """Key for duplicate detection: case, punctuation and spacing ignored."""
    return " ".join(re.sub(r"[^\w]+", " ", title.casefold()).split())


def limit_error(drafts: Iterable[TaskProposalDraft], spec: TaskProposalSpec) -> Optional[str]:
    """Why *spec* may not become a new draft of this dialogue, or ``None``.

    A revision (``replaces_proposal_id``) of a pending draft replaces it, so it
    neither counts against the pending limit nor collides with its own title.
    """
    drafts = list(drafts)
    replaced = spec.replaces_proposal_id
    if replaced is not None:
        target = next((d for d in drafts if d.proposal_id == replaced), None)
        if target is None:
            return f"proposal {replaced} does not exist in this dialogue"
        if target.status != "pending":
            return f"proposal {replaced} is already {target.status}; propose a new task instead"
    live = [d for d in drafts if d.status in ("pending", "approved") and d.proposal_id != replaced]
    key = normalize_title(spec.title)
    duplicate = next((d for d in live if normalize_title(d.spec.title) == key), None)
    if duplicate is not None:
        return (
            f"a proposal with this title already exists ({duplicate.proposal_id}, "
            f"{duplicate.status}); revise it with replaces_proposal_id instead"
        )
    if sum(d.status == "approved" for d in drafts) >= MAX_APPROVED_PER_SESSION:
        return (
            f"this dialogue already has {MAX_APPROVED_PER_SESSION} approved proposals; "
            "mention further work in your reply instead"
        )
    if replaced is None and sum(d.status == "pending" for d in drafts) >= MAX_PENDING_PER_SESSION:
        return (
            f"{MAX_PENDING_PER_SESSION} proposals are still waiting for the user; "
            "wait for a decision or revise one of them"
        )
    return None


def render_task_description(spec: TaskProposalSpec) -> str:
    """The task description the executor reads: the approved spec as markdown."""
    parts = ["## Problem", spec.problem]
    if spec.context:
        parts += ["## Context", spec.context]
    parts.append("## Acceptance criteria")
    parts.append("\n".join(f"- {c}" for c in spec.acceptance_criteria))
    return "\n\n".join(parts)


class TaskProposalReviseRequest(BaseModel):
    """Body of ``POST .../task_proposals/{proposal_id}/edit``: what the user wants changed."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4_000)
