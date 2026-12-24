"""Pipelines: saved task-graph templates and their runs.

internal design notes E3. A ``pipeline_def`` is a template in
one room; every save writes an immutable ``pipeline_version`` (the ``spec``
JSON, checked by core/pipelines/spec.py). Nodes name *roles*;
``pipeline_role`` binds a role to an agent of the room, so a template can be
exported without agents and re-bound on import. A ``pipeline_run`` pins one
version and owns the tasks it created (``Task.pipeline_run_id``).

``created_by`` carries no foreign key: erasing a user must not trip over the
templates of rooms they had (room deletion removes those itself).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID, uuid4

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, UniqueConstraint
from sqlmodel import JSON, Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# pipeline_run.status
RUN_QUEUED = "queued"
RUN_RUNNING = "running"
# E4: the run waits for its one final review.
RUN_WAITING_REVIEW = "waiting_review"
RUN_SUCCEEDED = "succeeded"
RUN_PARTIAL = "partial"
RUN_FAILED = "failed"
RUN_CANCELLED = "cancelled"
# A trigger found nothing to do (E8–E9); no tasks are created.
RUN_SKIPPED = "skipped"

RUN_ACTIVE_STATUSES = frozenset({RUN_RUNNING, RUN_WAITING_REVIEW})
RUN_TERMINAL_STATUSES = frozenset({
    RUN_SUCCEEDED, RUN_PARTIAL, RUN_FAILED, RUN_CANCELLED, RUN_SKIPPED,
})

TRIGGER_MANUAL = "manual"
TRIGGER_AGENT = "agent"
TRIGGER_CRON = "cron"
TRIGGER_WEBHOOK = "webhook"
# A run started because another pipeline of the room finished
# (internal design notes); its trigger row has
# type TRIGGER_PIPELINE_FINISHED.
TRIGGER_PIPELINE = "pipeline"
TRIGGER_TYPES = frozenset({
    TRIGGER_MANUAL, TRIGGER_AGENT, TRIGGER_CRON, TRIGGER_WEBHOOK, TRIGGER_PIPELINE,
})
# pipeline_trigger.type of the chain trigger (core/pipelines/chain.py).
TRIGGER_PIPELINE_FINISHED = "pipeline_finished"


class PipelineDef(SQLModel, table=True):
    __tablename__ = "pipeline_def"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    room_id: UUID = Field(foreign_key="room.id", index=True)
    name: str = Field(sa_column=Column(String(120), nullable=False))
    description: str = Field(default="", sa_column=Column(Text, nullable=False, server_default=""))
    created_by: Optional[UUID] = Field(default=None)
    archived_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    current_version: int = Field(default=1, sa_column=Column(Integer, nullable=False, server_default="1"))
    # How many runs of this template may run at once. 1 in the MVP; the room
    # queue (one run per room, R18) is the stricter limit anyway.
    concurrency: int = Field(default=1, sa_column=Column(Integer, nullable=False, server_default="1"))
    created_at: datetime = Field(
        default_factory=_utcnow, sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    updated_at: datetime = Field(
        default_factory=_utcnow, sa_column=Column(DateTime(timezone=True), nullable=False)
    )


class PipelineVersion(SQLModel, table=True):
    __tablename__ = "pipeline_version"
    __table_args__ = (UniqueConstraint("def_id", "version", name="uq_pipeline_version_def_version"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    def_id: UUID = Field(foreign_key="pipeline_def.id", index=True)
    version: int = Field(sa_column=Column(Integer, nullable=False))
    spec: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(
        default_factory=_utcnow, sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    created_by: Optional[UUID] = Field(default=None)


class PipelineRole(SQLModel, table=True):
    __tablename__ = "pipeline_role"

    def_id: UUID = Field(foreign_key="pipeline_def.id", primary_key=True)
    role_key: str = Field(sa_column=Column(String(40), primary_key=True))
    # NULL — not bound yet (a fresh import); a run refuses to start then.
    agent_id: Optional[UUID] = Field(default=None, foreign_key="agent.id")


class PipelineRun(SQLModel, table=True):
    __tablename__ = "pipeline_run"
    __table_args__ = (
        UniqueConstraint("def_id", "idempotency_key", name="uq_pipeline_run_idempotency"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    def_id: UUID = Field(foreign_key="pipeline_def.id", index=True)
    version_id: UUID = Field(foreign_key="pipeline_version.id")
    room_id: UUID = Field(foreign_key="room.id", index=True)
    status: str = Field(default=RUN_QUEUED, sa_column=Column(String(20), nullable=False, index=True))
    trigger_type: str = Field(default=TRIGGER_MANUAL, sa_column=Column(String(20), nullable=False))
    trigger_payload: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    input: Optional[Any] = Field(default=None, sa_column=Column(JSON, nullable=True))
    idempotency_key: Optional[str] = Field(default=None, sa_column=Column(String(200), nullable=True))
    queued_at: datetime = Field(
        default_factory=_utcnow, sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    started_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    finished_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    run_branch: Optional[str] = Field(default=None, sa_column=Column(String, nullable=True))
    report: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    error: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    # Engine bookkeeping (core/pipelines/runs.py): per top-level node whether
    # its tasks exist yet, approval clocks, time spent waiting on a person.
    state: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_by: Optional[UUID] = Field(default=None)


class PipelineTrigger(SQLModel, table=True):
    """What starts a pipeline without a person (E8 cron, E9 webhook).

    ``config`` for ``cron``: ``{"cron": "0 9 * * 1-5", "timezone":
    "Europe/Berlin", "input": {...}}`` — the zone is the saving user's Hub
    setting at the time of saving (R17); ``next_fire_at`` is UTC.

    ``config`` for ``webhook``: ``{"auth", "filters", "input_map",
    "idempotency_path", "max_runs_per_hour", "input"}``
    (core/pipelines/webhooks.py); ``secret_ref`` is the room secret binding
    holding its key, ``cursor`` the last delivery and the hourly run count.
    """

    __tablename__ = "pipeline_trigger"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    def_id: UUID = Field(foreign_key="pipeline_def.id", index=True)
    type: str = Field(sa_column=Column(String(20), nullable=False))
    config: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    # E9: the last delivery and the hourly run window / the key's room secret binding.
    cursor: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    secret_ref: Optional[str] = Field(default=None, sa_column=Column(String(200), nullable=True))
    enabled: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default="true"))
    next_fire_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True, index=True)
    )
    last_fired_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    last_run_id: Optional[UUID] = Field(default=None)
    # Why the last fire did not queue a run (unbound role, bad input …).
    last_error: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    created_by: Optional[UUID] = Field(default=None)
    created_at: datetime = Field(
        default_factory=_utcnow, sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    updated_at: datetime = Field(
        default_factory=_utcnow, sa_column=Column(DateTime(timezone=True), nullable=False)
    )
