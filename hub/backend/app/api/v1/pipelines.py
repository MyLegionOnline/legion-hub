"""Pipelines API (internal design notes E3).

Templates live in one room (R2): every save of the spec writes a new
immutable version; roles bind template roles to the room's agents. Runs pin
the version current at the time they were queued.

Routes (prefix ``/api/v1/rooms``)::

    GET    /{room}/pipelines                       list templates
    POST   /{room}/pipelines                       create (spec validated)
    POST   /{room}/pipelines/validate              validate a spec, save nothing
    POST   /{room}/pipelines/import                create from an export
    GET    /{room}/pipelines/{id}                  template + current spec + roles
    PATCH  /{room}/pipelines/{id}                  rename / new version of the spec
    DELETE /{room}/pipelines/{id}                  archive
    GET    /{room}/pipelines/{id}/versions         versions
    GET    /{room}/pipelines/{id}/versions/{n}     one version's spec
    PUT    /{room}/pipelines/{id}/roles            bind roles to agents
    GET    /{room}/pipelines/{id}/export           JSON without agents
    POST   /{room}/pipelines/{id}/runs             queue a run
    GET    /{room}/pipelines/{id}/runs             runs of a template
    GET    /{room}/pipeline-runs                   runs of the room
    GET    /{room}/pipeline-runs/{run_id}          run + its tasks
    POST   /{room}/pipeline-runs/{run_id}/cancel   cancel a run
    POST   /{room}/pipeline-runs/{run_id}/review   approve / reject the final review (E4)
    POST   /{room}/pipeline-runs/{run_id}/merge-branch  merge the run's branch (Git panel)
    POST   /{room}/pipelines/proposals/{msg}/save    save a ChatMaster proposal card (E7)
    POST   /{room}/pipelines/proposals/{msg}/dismiss dismiss it
    POST   /{room}/pipelines/schedule-preview      next fires of a cron schedule or rule (E8, E10)
    GET    /{room}/pipelines/{id}/triggers         schedules, webhooks, chain triggers of a template
    POST   /{room}/pipelines/{id}/triggers         add one (cron / webhook / pipeline_finished)
    PATCH  /{room}/pipelines/{id}/triggers/{t}     change / enable / disable it
    DELETE /{room}/pipelines/{id}/triggers/{t}     delete it
    POST   /{room}/pipelines/{id}/triggers/{t}/rotate-secret  new webhook key (E9)
    POST   /{room}/pipelines/{id}/webhook/{t}      a webhook delivery (no login: key)
    POST   /{room}/pipelines/trigger-proposals/{msg}/save    create/change a trigger ChatMaster proposed
    POST   /{room}/pipelines/trigger-proposals/{msg}/dismiss dismiss it
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.api import deps
from app.core.pipelines import chain as pchain
from app.core.pipelines import cron
from app.core.pipelines import rule as prule
from app.core.pipelines import runs as engine
from app.core.pipelines import triggers as ptriggers
from app.core.pipelines import webhooks as pwebhooks
from app.core.pipelines.spec import validate_spec
from app.db.session import get_session
from app.models.pipeline import (
    TRIGGER_CRON,
    TRIGGER_MANUAL,
    TRIGGER_PIPELINE,
    TRIGGER_PIPELINE_FINISHED,
    TRIGGER_WEBHOOK,
    PipelineDef,
    PipelineRole,
    PipelineRun,
    PipelineTrigger,
    PipelineVersion,
)
from app.models.message import Message
from app.models.room import RoomAgentLink, RoomUserLink
from app.models.task import Task
from app.models.user import User

router = APIRouter()

EXPORT_FORMAT = "legion.pipeline/v1"


class SpecBody(BaseModel):
    spec: dict


class PipelineCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    spec: dict
    roles: dict[str, Optional[UUID]] = Field(default_factory=dict)


class PipelineUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    description: Optional[str] = None
    spec: Optional[dict] = None


class PipelineImport(BaseModel):
    format: Optional[str] = None
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    spec: dict
    roles: dict[str, Optional[UUID]] = Field(default_factory=dict)


class ReviewBody(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    force: bool = False
    note: Optional[str] = Field(default=None, max_length=2000)


class ProposalSave(BaseModel):
    """E7: the person saves a ChatMaster proposal card, maybe renamed and re-bound."""
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    description: Optional[str] = None
    roles: dict[str, Optional[UUID]] = Field(default_factory=dict)
    # Save over a template that changed since the proposal was made.
    force: bool = False


class RunCreate(BaseModel):
    input: Any = None
    idempotency_key: Optional[str] = Field(default=None, max_length=200)


class SchedulePreview(BaseModel):
    # One of the two (E10): a cron expression or a calendar rule.
    cron: Optional[str] = Field(default=None, max_length=200)
    rule: Optional[dict] = None
    # Default: the caller's time zone setting.
    timezone: Optional[str] = Field(default=None, max_length=64)


class TriggerCreate(BaseModel):
    type: str = TRIGGER_CRON
    # cron: an expression or a calendar rule (E10), not both
    cron: Optional[str] = Field(default=None, max_length=200)
    rule: Optional[dict] = None
    input: Any = None
    enabled: bool = True
    # webhook (E9)
    auth: Optional[str] = None
    filters: Optional[list] = None
    input_map: Optional[dict] = None
    idempotency_path: Optional[str] = Field(default=None, max_length=200)
    max_runs_per_hour: Optional[int] = None
    # pipeline_finished (chain triggers E2)
    source_pipeline_id: Optional[str] = Field(default=None, max_length=64)
    statuses: Optional[list] = None


class TriggerUpdate(BaseModel):
    # Setting one of cron / rule replaces the schedule (and drops the other).
    cron: Optional[str] = Field(default=None, max_length=200)
    rule: Optional[dict] = None
    input: Any = None
    enabled: Optional[bool] = None
    auth: Optional[str] = None
    filters: Optional[list] = None
    input_map: Optional[dict] = None
    idempotency_path: Optional[str] = Field(default=None, max_length=200)
    max_runs_per_hour: Optional[int] = None
    source_pipeline_id: Optional[str] = Field(default=None, max_length=64)
    statuses: Optional[list] = None


_WEBHOOK_FIELDS = ("auth", "filters", "input_map", "idempotency_path", "max_runs_per_hour", "input")
_CHAIN_FIELDS = ("source_pipeline_id", "statuses", "filters", "input_map", "max_runs_per_hour", "input")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


async def _member(room_id: UUID, user: User, db: AsyncSession) -> None:
    row = (
        await db.execute(
            select(RoomUserLink).where(
                RoomUserLink.room_id == room_id, RoomUserLink.user_id == user.id,
            )
        )
    ).scalars().first()
    if row is None:
        raise HTTPException(status_code=403, detail="Not a member of this room")


async def _def(room_id: UUID, def_id: UUID, db: AsyncSession, *, archived: bool = False) -> PipelineDef:
    pdef = await db.get(PipelineDef, def_id)
    if pdef is None or pdef.room_id != room_id or (pdef.archived_at is not None and not archived):
        raise HTTPException(status_code=404, detail="Pipeline not found")
    return pdef


async def _version(pdef: PipelineDef, version: int, db: AsyncSession) -> PipelineVersion:
    row = (
        await db.execute(
            select(PipelineVersion).where(
                PipelineVersion.def_id == pdef.id, PipelineVersion.version == version,
            )
        )
    ).scalars().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Version not found")
    return row


def _invalid(errors: list[str], warnings: list[str] | None = None) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"message": "The pipeline spec is not valid", "errors": errors,
                "warnings": warnings or []},
    )


async def _check_agents(room_id: UUID, roles: dict[str, Optional[UUID]], declared: set[str],
                        db: AsyncSession) -> None:
    errors: list[str] = []
    room_agents = {
        r[0] for r in (
            await db.execute(select(RoomAgentLink.agent_id).where(RoomAgentLink.room_id == room_id))
        ).all()
    }
    for role, agent_id in roles.items():
        if role not in declared:
            errors.append(f"roles.{role}: not a role of this pipeline")
        elif agent_id is not None and agent_id not in room_agents:
            errors.append(f"roles.{role}: the agent is not in this room")
    if errors:
        raise HTTPException(status_code=422, detail={"message": "Invalid role binding", "errors": errors})


async def _sync_roles(pdef: PipelineDef, declared: set[str], db: AsyncSession,
                      bind: dict[str, Optional[UUID]] | None = None) -> None:
    """Keep one row per declared role; drop rows of removed roles."""
    rows = {
        r.role_key: r for r in (
            await db.execute(select(PipelineRole).where(PipelineRole.def_id == pdef.id))
        ).scalars().all()
    }
    for key, row in rows.items():
        if key not in declared:
            await db.delete(row)
    for key in declared:
        row = rows.get(key)
        if row is None:
            row = PipelineRole(def_id=pdef.id, role_key=key, agent_id=None)
        if bind and key in bind:
            row.agent_id = bind[key]
        db.add(row)


async def _roles_out(pdef: PipelineDef, db: AsyncSession) -> dict[str, Optional[str]]:
    bound = await engine.bound_roles(pdef.id, db)
    return {k: (str(v) if v else None) for k, v in sorted(bound.items())}


def _run_source(run: PipelineRun) -> Optional[dict]:
    if run.trigger_type != TRIGGER_PIPELINE:
        return None
    payload = run.trigger_payload or {}
    return {
        "pipeline_id": payload.get("source_pipeline_id"),
        "pipeline_name": None,  # filled by _with_source_names
        "run_id": payload.get("source_run_id"),
        "status": payload.get("source_status"),
        "trigger_id": payload.get("trigger_id"),
        "depth": payload.get("depth"),
    }


async def _with_source_names(outs: list[dict], db: AsyncSession) -> list[dict]:
    """Name the source pipeline of runs a chain trigger started (one query)."""
    ids: set[UUID] = set()
    for out in outs:
        src = out.get("source")
        if src and src.get("pipeline_id"):
            try:
                ids.add(UUID(str(src["pipeline_id"])))
            except ValueError:
                pass
    if not ids:
        return outs
    names = {str(i): n for i, n in (
        await db.execute(select(PipelineDef.id, PipelineDef.name).where(PipelineDef.id.in_(ids)))
    ).all()}
    for out in outs:
        src = out.get("source")
        if src:
            src["pipeline_name"] = names.get(str(src.get("pipeline_id")))
    return outs


def _run_out(run: PipelineRun, *, name: Optional[str] = None) -> dict:
    state = run.state or {}
    return {
        "id": str(run.id),
        "pipeline_id": str(run.def_id),
        "pipeline_name": name,
        "version": state.get("version"),
        "room_id": str(run.room_id),
        "status": run.status,
        "waiting_human": bool(state.get("waiting_human")),
        "trigger_type": run.trigger_type,
        # E8: a scheduled run carries its trigger and scheduled time.
        "trigger_payload": run.trigger_payload,
        # Chain triggers E2: the run whose end started this one.
        "source": _run_source(run),
        "input": run.input,
        "idempotency_key": run.idempotency_key,
        "queued_at": run.queued_at,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "run_branch": run.run_branch,
        "report": run.report,
        "error": run.error,
        "nodes": {k: v for k, v in (state.get("nodes") or {}).items()},
        # E4: the run's final review and what its branch became.
        "review": state.get("review"),
        "git": state.get("git"),
        "created_by": str(run.created_by) if run.created_by else None,
    }


def _task_out(task: Task) -> dict:
    return {
        "id": str(task.id),
        "title": task.title,
        "state": task.state.value,
        "node_key": task.pipeline_node_key,
        "item_index": task.pipeline_item_index,
        "assigned_agent_id": str(task.assigned_agent_id) if task.assigned_agent_id else None,
        "checkpoint_kind": task.checkpoint_kind,
        "stop_reason": task.stop_reason,
        "retry_count": task.retry_count,
        "auto_retry_count": task.auto_retry_count,
        "output": task.output,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }


async def _def_out(pdef: PipelineDef, db: AsyncSession, *, with_spec: bool,
                   downstream: Optional[dict[UUID, list[dict]]] = None) -> dict:
    out: dict[str, Any] = {
        "id": str(pdef.id),
        "room_id": str(pdef.room_id),
        "name": pdef.name,
        "description": pdef.description,
        "current_version": pdef.current_version,
        "archived_at": pdef.archived_at,
        "created_at": pdef.created_at,
        "updated_at": pdef.updated_at,
        "roles": await _roles_out(pdef, db),
    }
    last = (
        await db.execute(
            select(PipelineRun)
            .where(PipelineRun.def_id == pdef.id)
            .order_by(PipelineRun.queued_at.desc())
            .limit(1)
        )
    ).scalars().first()
    out["last_run"] = _run_out(last, name=pdef.name) if last else None
    if out["last_run"]:
        await _with_source_names([out["last_run"]], db)
    # Chain triggers E2: the pipelines this one's end starts.
    if downstream is None:
        downstream = await pchain.downstream(db, pdef.room_id)
    out["downstream"] = downstream.get(pdef.id, [])
    if with_spec:
        version = await _version(pdef, pdef.current_version, db)
        out["spec"] = version.spec
        out["warnings"] = validate_spec(version.spec).warnings
    return out


async def _create(room_id: UUID, user: User, db: AsyncSession, *, name: str, description: str,
                  spec: dict, roles: dict[str, Optional[UUID]]) -> PipelineDef:
    result = validate_spec(spec)
    if not result.ok:
        raise _invalid(result.errors, result.warnings)
    declared = set((result.spec or {}).get("roles") or {})
    await _check_agents(room_id, roles, declared, db)
    pdef = PipelineDef(room_id=room_id, name=name.strip(), description=description,
                       created_by=user.id, current_version=1)
    db.add(pdef)
    await db.flush()
    db.add(PipelineVersion(def_id=pdef.id, version=1, spec=result.spec, created_by=user.id))
    await _sync_roles(pdef, declared, db, roles)
    await db.commit()
    await db.refresh(pdef)
    return pdef


async def _save_spec(pdef: PipelineDef, spec: dict, user: User, db: AsyncSession,
                     bind: dict[str, Optional[UUID]] | None = None) -> None:
    """Write *spec* as a new version when it differs from the current one."""
    result = validate_spec(spec)
    if not result.ok:
        raise _invalid(result.errors, result.warnings)
    declared = set((result.spec or {}).get("roles") or {})
    if bind:
        await _check_agents(pdef.room_id, bind, declared, db)
    current = await _version(pdef, pdef.current_version, db)
    if result.spec != current.spec:
        # Every save is a new immutable version; running runs keep theirs.
        latest = (
            await db.execute(
                select(func.max(PipelineVersion.version)).where(PipelineVersion.def_id == pdef.id)
            )
        ).scalar_one() or 0
        db.add(PipelineVersion(def_id=pdef.id, version=latest + 1, spec=result.spec,
                               created_by=user.id))
        pdef.current_version = latest + 1
    await _sync_roles(pdef, declared, db, bind)


# ---------------------------------------------------------------------------
# templates
# ---------------------------------------------------------------------------


@router.get("/{room_id}/pipelines")
async def list_pipelines(
    room_id: UUID,
    include_archived: bool = False,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    q = select(PipelineDef).where(PipelineDef.room_id == room_id)
    if not include_archived:
        q = q.where(PipelineDef.archived_at.is_(None))
    rows = (await db.execute(q.order_by(PipelineDef.name))).scalars().all()
    links = await pchain.downstream(db, room_id)
    return [await _def_out(p, db, with_spec=False, downstream=links) for p in rows]


@router.post("/{room_id}/pipelines/validate")
async def validate_pipeline_spec(
    room_id: UUID,
    body: SpecBody,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    return validate_spec(body.spec).as_dict()


@router.post("/{room_id}/pipelines", status_code=201)
async def create_pipeline(
    room_id: UUID,
    body: PipelineCreate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _create(room_id, current_user, db, name=body.name, description=body.description,
                         spec=body.spec, roles=body.roles)
    return await _def_out(pdef, db, with_spec=True)


@router.post("/{room_id}/pipelines/import", status_code=201)
async def import_pipeline(
    room_id: UUID,
    body: PipelineImport,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    if body.format not in (None, EXPORT_FORMAT):
        raise HTTPException(status_code=422, detail=f"Unknown export format {body.format!r}")
    pdef = await _create(room_id, current_user, db, name=body.name, description=body.description,
                         spec=body.spec, roles=body.roles)
    return await _def_out(pdef, db, with_spec=True)


@router.get("/{room_id}/pipelines/{pipeline_id}")
async def get_pipeline(
    room_id: UUID,
    pipeline_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db, archived=True)
    return await _def_out(pdef, db, with_spec=True)


@router.patch("/{room_id}/pipelines/{pipeline_id}")
async def update_pipeline(
    room_id: UUID,
    pipeline_id: UUID,
    body: PipelineUpdate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db)
    if body.name is not None:
        pdef.name = body.name.strip()
    if body.description is not None:
        pdef.description = body.description
    if body.spec is not None:
        await _save_spec(pdef, body.spec, current_user, db)
    pdef.updated_at = datetime.now(timezone.utc)
    db.add(pdef)
    await db.commit()
    await db.refresh(pdef)
    return await _def_out(pdef, db, with_spec=True)


@router.delete("/{room_id}/pipelines/{pipeline_id}", status_code=204)
async def archive_pipeline(
    room_id: UUID,
    pipeline_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db)
    pdef.archived_at = datetime.now(timezone.utc)
    db.add(pdef)
    # An archived pipeline runs on no schedule (E8).
    for trig in (
        await db.execute(select(PipelineTrigger).where(PipelineTrigger.def_id == pdef.id))
    ).scalars().all():
        trig.enabled = False
        trig.next_fire_at = None
        db.add(trig)
    await db.commit()


@router.get("/{room_id}/pipelines/{pipeline_id}/versions")
async def list_versions(
    room_id: UUID,
    pipeline_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db, archived=True)
    rows = (
        await db.execute(
            select(PipelineVersion)
            .where(PipelineVersion.def_id == pdef.id)
            .order_by(PipelineVersion.version.desc())
        )
    ).scalars().all()
    return [
        {"version": v.version, "created_at": v.created_at,
         "created_by": str(v.created_by) if v.created_by else None,
         "current": v.version == pdef.current_version}
        for v in rows
    ]


@router.get("/{room_id}/pipelines/{pipeline_id}/versions/{version}")
async def get_version(
    room_id: UUID,
    pipeline_id: UUID,
    version: int,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db, archived=True)
    row = await _version(pdef, version, db)
    return {"version": row.version, "spec": row.spec, "created_at": row.created_at,
            "current": row.version == pdef.current_version}


@router.put("/{room_id}/pipelines/{pipeline_id}/roles")
async def bind_roles(
    room_id: UUID,
    pipeline_id: UUID,
    body: dict[str, Optional[UUID]],
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db)
    current = await _version(pdef, pdef.current_version, db)
    declared = set((current.spec or {}).get("roles") or {})
    await _check_agents(room_id, body, declared, db)
    await _sync_roles(pdef, declared, db, body)
    await db.commit()
    return await _roles_out(pdef, db)


@router.get("/{room_id}/pipelines/{pipeline_id}/export")
async def export_pipeline(
    room_id: UUID,
    pipeline_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db, archived=True)
    current = await _version(pdef, pdef.current_version, db)
    # No agents: the importing room binds the roles itself (R2).
    return {"format": EXPORT_FORMAT, "name": pdef.name, "description": pdef.description,
            "spec": current.spec}


# ---------------------------------------------------------------------------
# runs
# ---------------------------------------------------------------------------


@router.post("/{room_id}/pipelines/{pipeline_id}/runs", status_code=201)
async def start_run(
    room_id: UUID,
    pipeline_id: UUID,
    body: RunCreate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db)
    try:
        run, created = await engine.create_run(
            pdef, db,
            run_input=body.input,
            trigger_type=TRIGGER_MANUAL,
            created_by=current_user.id,
            idempotency_key=body.idempotency_key,
        )
    except engine.RunInputError as exc:
        raise HTTPException(status_code=422, detail={"message": "The run cannot start",
                                                      "errors": exc.errors})
    out = _run_out(run, name=pdef.name)
    out["created"] = created
    return out


@router.get("/{room_id}/pipelines/{pipeline_id}/runs")
async def list_pipeline_runs(
    room_id: UUID,
    pipeline_id: UUID,
    limit: int = 50,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db, archived=True)
    rows = (
        await db.execute(
            select(PipelineRun)
            .where(PipelineRun.def_id == pdef.id)
            .order_by(PipelineRun.queued_at.desc())
            .limit(max(1, min(limit, 200)))
        )
    ).scalars().all()
    return await _with_source_names([_run_out(r, name=pdef.name) for r in rows], db)


@router.get("/{room_id}/pipeline-runs")
async def list_room_runs(
    room_id: UUID,
    status: Optional[str] = None,
    limit: int = 50,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    q = select(PipelineRun, PipelineDef.name).join(PipelineDef, PipelineDef.id == PipelineRun.def_id) \
        .where(PipelineRun.room_id == room_id)
    if status:
        q = q.where(PipelineRun.status == status)
    rows = (await db.execute(q.order_by(PipelineRun.queued_at.desc()).limit(max(1, min(limit, 200))))).all()
    return await _with_source_names([_run_out(run, name=name) for run, name in rows], db)


async def _run(room_id: UUID, run_id: UUID, db: AsyncSession) -> PipelineRun:
    run = await db.get(PipelineRun, run_id)
    if run is None or run.room_id != room_id:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


@router.get("/{room_id}/pipeline-runs/{run_id}")
async def get_run(
    room_id: UUID,
    run_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    run = await _run(room_id, run_id, db)
    pdef = await db.get(PipelineDef, run.def_id)
    out = _run_out(run, name=pdef.name if pdef else None)
    await _with_source_names([out], db)
    out["tasks"] = [_task_out(t) for t in await engine.run_tasks(run.id, db)]
    return out


@router.post("/{room_id}/pipeline-runs/{run_id}/cancel")
async def cancel_run(
    room_id: UUID,
    run_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    run = await _run(room_id, run_id, db)
    run = await engine.cancel_run(run, db)
    pdef = await db.get(PipelineDef, run.def_id)
    return (await _with_source_names([_run_out(run, name=pdef.name if pdef else None)], db))[0]


@router.post("/{room_id}/pipeline-runs/{run_id}/review")
async def review_run(
    room_id: UUID,
    run_id: UUID,
    body: ReviewBody,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    """Approve (merge the run branch into the working branch) or reject a run
    waiting for its final review. ``force`` approves over red or missing checks."""
    from app.core.pipelines.landing import ReviewError

    await _member(room_id, current_user, db)
    run = await _run(room_id, run_id, db)
    try:
        run = await engine.resolve_review(
            run, db, decision=body.decision, force=body.force, note=body.note,
        )
    except ReviewError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": str(exc), **exc.extra},
        )
    pdef = await db.get(PipelineDef, run.def_id)
    return (await _with_source_names([_run_out(run, name=pdef.name if pdef else None)], db))[0]


@router.post("/{room_id}/pipeline-runs/{run_id}/merge-branch")
async def merge_run_branch(
    room_id: UUID,
    run_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    """The Git panel's merge button on a ``pipeline/…`` branch: approves a run
    waiting for its final review, or merges the kept branch of a finished one."""
    from app.core.pipelines.landing import ReviewError

    await _member(room_id, current_user, db)
    run = await _run(room_id, run_id, db)
    try:
        target = await engine.merge_run_branch(run, db)
    except ReviewError as exc:
        raise HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc), **exc.extra})
    return {"ok": True, "target": target}


# ---------------------------------------------------------------------------
# ChatMaster proposals (E7)
# ---------------------------------------------------------------------------


async def _proposal(room_id: UUID, message_id: UUID, db: AsyncSession) -> Message:
    from app.core.pipelines.proposals import PIPELINE_PROPOSED

    msg = await db.get(Message, message_id)
    if msg is None or msg.room_id != room_id or msg.event_type != PIPELINE_PROPOSED:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return msg


def _proposal_closed(md: dict) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"code": f"already_{md.get('status')}", "message": f"This proposal is already {md.get('status')}",
                "pipeline_id": md.get("saved_pipeline_id") or md.get("pipeline_id"),
                "version": md.get("saved_version")},
    )


async def _close_proposal(msg: Message, user: User, db: AsyncSession, **changes: Any) -> dict:
    md = {**(msg.event_metadata or {}), **changes,
          "resolved_by": str(user.id), "resolved_at": datetime.now(timezone.utc).isoformat()}
    msg.event_metadata = md  # a new dict: JSON columns do not track in-place edits
    db.add(msg)
    await db.commit()
    # No WS frame: another open card learns it on its own Save (409 already_saved).
    return md


@router.post("/{room_id}/pipelines/proposals/{message_id}/save")
async def save_proposal(
    room_id: UUID,
    message_id: UUID,
    body: ProposalSave,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    """Save the pipeline a ChatMaster proposed: a new template, or a new version
    of the one it changes. Roles from the body override the suggested ones."""
    from app.core.pipelines.proposals import PROPOSAL_PENDING, PROPOSAL_SAVED

    await _member(room_id, current_user, db)
    msg = await _proposal(room_id, message_id, db)
    md = dict(msg.event_metadata or {})
    if md.get("status") != PROPOSAL_PENDING:
        raise _proposal_closed(md)
    spec = md.get("spec")
    if not isinstance(spec, dict):
        raise HTTPException(status_code=422, detail="The proposal carries no spec")
    suggested: dict[str, Optional[UUID]] = {}
    for role, agent in (md.get("roles") or {}).items():
        try:
            suggested[role] = UUID(str(agent)) if agent else None
        except ValueError:
            suggested[role] = None
    roles = {**suggested, **body.roles}
    name = (body.name or md.get("name") or "").strip()
    description = body.description if body.description is not None else (md.get("description") or "")

    if md.get("pipeline_id"):
        pdef = await _def(room_id, UUID(md["pipeline_id"]), db)
        base = md.get("base_version")
        if base is not None and pdef.current_version != base and not body.force:
            raise HTTPException(
                status_code=409,
                detail={"code": "stale", "current_version": pdef.current_version, "base_version": base,
                        "message": f"The pipeline changed since this proposal (v{base} → "
                                   f"v{pdef.current_version}); saving replaces those changes"},
            )
        # Roles of the old version that the new spec drops are not the person's choice here.
        declared = set((validate_spec(spec).spec or {}).get("roles") or {})
        await _save_spec(pdef, spec, current_user, db, {k: v for k, v in roles.items() if k in declared})
        if name:
            pdef.name = name
        pdef.description = description
        pdef.updated_at = datetime.now(timezone.utc)
        db.add(pdef)
        await db.commit()
        await db.refresh(pdef)
    else:
        if not name:
            raise HTTPException(status_code=422, detail="A name is required")
        pdef = await _create(room_id, current_user, db, name=name, description=description,
                             spec=spec, roles=roles)
    await _close_proposal(msg, current_user, db, status=PROPOSAL_SAVED,
                          saved_pipeline_id=str(pdef.id), saved_version=pdef.current_version)
    return await _def_out(pdef, db, with_spec=True)


@router.post("/{room_id}/pipelines/proposals/{message_id}/dismiss")
async def dismiss_proposal(
    room_id: UUID,
    message_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    from app.core.pipelines.proposals import PROPOSAL_DISMISSED, PROPOSAL_PENDING

    await _member(room_id, current_user, db)
    msg = await _proposal(room_id, message_id, db)
    md = dict(msg.event_metadata or {})
    if md.get("status") != PROPOSAL_PENDING:
        raise _proposal_closed(md)
    md = await _close_proposal(msg, current_user, db, status=PROPOSAL_DISMISSED)
    return {"id": str(msg.id), "status": md["status"]}


# ---------------------------------------------------------------------------
# schedules (E8)
# ---------------------------------------------------------------------------


def _schedule_error(exc: cron.CronError) -> HTTPException:
    field = "rule" if isinstance(exc, prule.RuleError) else "cron"
    return HTTPException(status_code=422, detail={"message": "The schedule is not valid",
                                                  "errors": [f"{field}: {exc}"]})


async def _trigger(pdef: PipelineDef, trigger_id: UUID, db: AsyncSession) -> PipelineTrigger:
    trig = await db.get(PipelineTrigger, trigger_id)
    if trig is None or trig.def_id != pdef.id:
        raise HTTPException(status_code=404, detail="Trigger not found")
    return trig


async def _check_trigger_input(pdef: PipelineDef, run_input: Any, db: AsyncSession) -> None:
    current = await _version(pdef, pdef.current_version, db)
    errors = engine.input_errors(current.spec, run_input)
    if errors:
        raise HTTPException(status_code=422, detail={"message": "The run input is not valid",
                                                      "errors": errors})


@router.post("/{room_id}/pipelines/schedule-preview")
async def schedule_preview(
    room_id: UUID,
    body: SchedulePreview,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    """Next fires of a schedule, for the form; ``ok: false`` with the error."""
    await _member(room_id, current_user, db)
    tz_name = body.timezone or current_user.timezone or "UTC"
    try:
        part, fires = ptriggers.preview(body.cron, tz_name, rule_raw=body.rule)
    except cron.CronError as exc:
        return {"ok": False, "error": str(exc), "timezone": tz_name, "next_fires": []}
    # The rule as it would be saved (start filled, count → until) for the form.
    rule_out = part.get("rule")
    return {"ok": True, "error": None, "timezone": tz_name, "rule": rule_out,
            "rrule": prule.to_rrule(rule_out) if rule_out else None,
            "next_fires": [ptriggers._iso(t) for t in fires]}


async def _trigger_out(trig: PipelineTrigger, pdef: PipelineDef, db: AsyncSession) -> dict:
    if trig.type == TRIGGER_WEBHOOK:
        return pwebhooks.webhook_out(trig, pdef.room_id)
    if trig.type == TRIGGER_PIPELINE_FINISHED:
        source_id = pchain._uuid((trig.config or {}).get("source_pipeline_id"))
        source = await db.get(PipelineDef, source_id) if source_id else None
        if source is not None and source.room_id != pdef.room_id:
            source = None
        return pchain.chain_out(trig, source)
    return ptriggers.trigger_out(trig)


async def _chain_config(pdef: PipelineDef, raw: dict, db: AsyncSession, *,
                        trigger_id: Optional[UUID] = None, check_source: bool = True) -> dict:
    """The config of a chain trigger of *pdef*: valid, its source a live
    pipeline of the same room (R1), and closing no loop (R4 a)."""
    try:
        config = pchain.normalize_config(raw, def_id=pdef.id)
    except pchain.ChainConfigError as exc:
        raise HTTPException(status_code=422, detail={"message": "The trigger is not valid",
                                                      "errors": exc.errors})
    source_id = UUID(config["source_pipeline_id"])
    if check_source:
        source = await db.get(PipelineDef, source_id)
        if source is None or source.room_id != pdef.room_id or source.archived_at is not None:
            raise HTTPException(status_code=422, detail={
                "message": "The trigger is not valid",
                "errors": ["source_pipeline_id: no such pipeline in this room"],
            })
    looped = await pchain.loop_error(db, pdef.room_id, source_id, pdef.id, exclude_trigger_id=trigger_id)
    if looped is not None:
        message, loop = looped
        raise HTTPException(status_code=422, detail={
            "message": "The trigger would form a loop",
            "errors": [message],
            "loop": [str(i) for i in loop],
        })
    # Without input_map every run gets the static input: check it now.
    if not config["input_map"]:
        await _check_trigger_input(pdef, config["input"], db)
    return config


def _webhook_config(raw: dict) -> dict:
    try:
        return pwebhooks.normalize_config(raw)
    except pwebhooks.WebhookConfigError as exc:
        raise HTTPException(status_code=422, detail={"message": "The webhook is not valid",
                                                      "errors": exc.errors})


async def _check_webhook_input(pdef: PipelineDef, config: dict, db: AsyncSession) -> None:
    """Without ``input_map`` every run gets the static input: check it now.

    With a map the payload fills the input, so only a delivery can tell.
    """
    if not config["input_map"]:
        await _check_trigger_input(pdef, config["input"], db)


def _secret_label(pdef: PipelineDef) -> str:
    return f"Pipeline webhook: {pdef.name}"[:120]


@router.get("/{room_id}/pipelines/{pipeline_id}/triggers")
async def list_triggers(
    room_id: UUID,
    pipeline_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db, archived=True)
    rows = (
        await db.execute(
            select(PipelineTrigger)
            .where(PipelineTrigger.def_id == pdef.id)
            .order_by(PipelineTrigger.created_at)
        )
    ).scalars().all()
    return [await _trigger_out(t, pdef, db) for t in rows]


@router.post("/{room_id}/pipelines/{pipeline_id}/triggers", status_code=201)
async def create_trigger(
    room_id: UUID,
    pipeline_id: UUID,
    body: TriggerCreate,
    request: Request,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db)
    return await _create_trigger(pdef, body, current_user, db,
                                 source_ip=request.client.host if request.client else None)


async def _create_trigger(pdef: PipelineDef, body: TriggerCreate, current_user: User,
                          db: AsyncSession, *, source_ip: Optional[str] = None) -> dict:
    """A new trigger (the Triggers tab, or a ChatMaster proposal the person saved)."""
    room_id = pdef.room_id
    if body.type not in (TRIGGER_CRON, TRIGGER_WEBHOOK, TRIGGER_PIPELINE_FINISHED):
        raise HTTPException(status_code=422, detail=(
            "A trigger is a cron schedule, a webhook or pipeline_finished"
        ))
    count = (
        await db.execute(
            select(func.count()).select_from(PipelineTrigger).where(PipelineTrigger.def_id == pdef.id)
        )
    ).scalar_one()
    if count >= ptriggers.MAX_TRIGGERS_PER_PIPELINE:
        raise HTTPException(status_code=422, detail=(
            f"A pipeline has at most {ptriggers.MAX_TRIGGERS_PER_PIPELINE} triggers"
        ))

    if body.type == TRIGGER_WEBHOOK:
        config = _webhook_config(body.model_dump(include=set(_WEBHOOK_FIELDS)))
        await _check_webhook_input(pdef, config, db)
        trig = PipelineTrigger(
            def_id=pdef.id, type=TRIGGER_WEBHOOK, config=config,
            enabled=body.enabled, created_by=current_user.id,
        )
        db.add(trig)
        secret_ref, secret = await pwebhooks.create_secret(
            db, room_id=room_id, owner_id=current_user.id, label=_secret_label(pdef),
            source_ip=source_ip,
        )
        trig.secret_ref = secret_ref
        db.add(trig)
        await db.commit()
        await db.refresh(trig)
        out = await _trigger_out(trig, pdef, db)
        # Shown once: the Hub keeps only the encrypted copy.
        out["secret"] = secret
        return out

    if body.type == TRIGGER_PIPELINE_FINISHED:
        if body.cron is not None or body.rule is not None:
            raise HTTPException(status_code=422, detail="A pipeline_finished trigger has no schedule")
        config = await _chain_config(pdef, body.model_dump(include=set(_CHAIN_FIELDS)), db)
        # The cursor starts at created_at: runs of the source that finished
        # before the trigger existed start nothing (R6).
        trig = PipelineTrigger(
            def_id=pdef.id, type=TRIGGER_PIPELINE_FINISHED, config=config,
            enabled=body.enabled, created_by=current_user.id,
        )
        db.add(trig)
        await db.commit()
        await db.refresh(trig)
        return await _trigger_out(trig, pdef, db)

    # R17: the zone is the saving user's setting at the time of saving.
    tz_name = current_user.timezone or "UTC"
    now = datetime.now(timezone.utc)
    try:
        part, _schedule, _tz = ptriggers.check_schedule(body.cron, body.rule, tz_name, now)
    except cron.CronError as exc:
        raise _schedule_error(exc)
    run_input = {} if body.input is None else body.input
    await _check_trigger_input(pdef, run_input, db)
    trig = PipelineTrigger(
        def_id=pdef.id, type=TRIGGER_CRON,
        config={**part, "timezone": tz_name, "input": run_input},
        enabled=body.enabled, created_by=current_user.id,
    )
    trig.next_fire_at = ptriggers.compute_next(trig, now) if body.enabled else None
    db.add(trig)
    await db.commit()
    await db.refresh(trig)
    return ptriggers.trigger_out(trig)


async def _update_webhook(pdef: PipelineDef, trig: PipelineTrigger, body: TriggerUpdate,
                          db: AsyncSession) -> dict:
    current = pwebhooks.config_from(trig)
    changed = {k: getattr(body, k) for k in _WEBHOOK_FIELDS if k in body.model_fields_set}
    if changed:
        config = _webhook_config({**current, **changed})
        await _check_webhook_input(pdef, config, db)
        trig.config = config
        trig.last_error = None
    if body.enabled is not None:
        trig.enabled = body.enabled
    trig.updated_at = datetime.now(timezone.utc)
    db.add(trig)
    await db.commit()
    await db.refresh(trig)
    return await _trigger_out(trig, pdef, db)


async def _update_chain(pdef: PipelineDef, trig: PipelineTrigger, body: TriggerUpdate,
                        db: AsyncSession) -> dict:
    current = pchain.config_from(trig)
    changed = {k: getattr(body, k) for k in _CHAIN_FIELDS if k in body.model_fields_set}
    now = datetime.now(timezone.utc)
    if changed:
        new_source = "source_pipeline_id" in changed and \
            str(changed["source_pipeline_id"] or "").strip() != str(current["source_pipeline_id"])
        config = await _chain_config(pdef, {**current, **changed}, db,
                                     trigger_id=trig.id, check_source=new_source)
        trig.config = config
        trig.last_error = None
        if new_source:
            pchain.retarget(trig, now)
    if body.enabled is not None:
        pchain.set_enabled(trig, body.enabled, now)
    trig.updated_at = now
    db.add(trig)
    await db.commit()
    await db.refresh(trig)
    return await _trigger_out(trig, pdef, db)


@router.patch("/{room_id}/pipelines/{pipeline_id}/triggers/{trigger_id}")
async def update_trigger(
    room_id: UUID,
    pipeline_id: UUID,
    trigger_id: UUID,
    body: TriggerUpdate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db)
    trig = await _trigger(pdef, trigger_id, db)
    return await _update_trigger(pdef, trig, body, current_user, db)


async def _update_trigger(pdef: PipelineDef, trig: PipelineTrigger, body: TriggerUpdate,
                          current_user: User, db: AsyncSession) -> dict:
    """Change a trigger: only the fields set in *body*."""
    if trig.type == TRIGGER_WEBHOOK:
        if body.cron is not None or body.rule is not None:
            raise HTTPException(status_code=422, detail="A webhook has no schedule")
        return await _update_webhook(pdef, trig, body, db)
    if trig.type == TRIGGER_PIPELINE_FINISHED:
        if body.cron is not None or body.rule is not None:
            raise HTTPException(status_code=422, detail="A pipeline_finished trigger has no schedule")
        return await _update_chain(pdef, trig, body, db)
    config = dict(trig.config or {})
    now = datetime.now(timezone.utc)
    reschedule = False
    if body.cron is not None or body.rule is not None:
        tz_name = current_user.timezone or "UTC"
        try:
            part, _schedule, _tz = ptriggers.check_schedule(body.cron, body.rule, tz_name, now)
        except cron.CronError as exc:
            raise _schedule_error(exc)
        config.pop("cron", None)
        config.pop("rule", None)
        config.update(part)
        config["timezone"] = tz_name
        reschedule = True
    if "input" in body.model_fields_set:
        run_input = {} if body.input is None else body.input
        await _check_trigger_input(pdef, run_input, db)
        config["input"] = run_input
    if body.enabled is not None and body.enabled != trig.enabled:
        trig.enabled = body.enabled
        reschedule = True
    if reschedule:
        config.pop("last_skip", None)
    trig.config = config
    if reschedule:
        # Enabling again does not fire the slots missed while disabled.
        trig.next_fire_at = ptriggers.compute_next(trig, now) if trig.enabled else None
        trig.last_error = None
    trig.updated_at = now
    db.add(trig)
    await db.commit()
    await db.refresh(trig)
    return ptriggers.trigger_out(trig)


@router.post("/{room_id}/pipelines/{pipeline_id}/triggers/{trigger_id}/rotate-secret")
async def rotate_webhook_secret(
    room_id: UUID,
    pipeline_id: UUID,
    trigger_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    """A new webhook key; the old one stops working at once."""
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db)
    trig = await _trigger(pdef, trigger_id, db)
    if trig.type != TRIGGER_WEBHOOK:
        raise HTTPException(status_code=422, detail="Only a webhook has a key")
    old_ref = trig.secret_ref
    secret_ref, secret = await pwebhooks.create_secret(
        db, room_id=room_id, owner_id=current_user.id, label=_secret_label(pdef),
        source_ip=request.client.host if request.client else None,
    )
    await pwebhooks.drop_secret(db, old_ref)
    trig.secret_ref = secret_ref
    trig.updated_at = datetime.now(timezone.utc)
    db.add(trig)
    await db.commit()
    await db.refresh(trig)
    out = await _trigger_out(trig, pdef, db)
    out["secret"] = secret
    return out


@router.delete("/{room_id}/pipelines/{pipeline_id}/triggers/{trigger_id}", status_code=204)
async def delete_trigger(
    room_id: UUID,
    pipeline_id: UUID,
    trigger_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    await _member(room_id, current_user, db)
    pdef = await _def(room_id, pipeline_id, db, archived=True)
    trig = await _trigger(pdef, trigger_id, db)
    if trig.type == TRIGGER_WEBHOOK:
        await pwebhooks.drop_secret(db, trig.secret_ref)
    await db.delete(trig)
    await db.commit()


# ---------------------------------------------------------------------------
# webhook deliveries (E9) — no login: the trigger's key authenticates
# ---------------------------------------------------------------------------


def _reply(status_code: int, body: dict, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=body, headers=headers)


@router.post("/{room_id}/pipelines/{pipeline_id}/webhook/{trigger_id}")
async def receive_webhook(
    room_id: UUID,
    pipeline_id: UUID,
    trigger_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_session),
):
    """Start a run from an outside system (R20).

    404 — no such webhook (or the pipeline is archived); 429 — too many
    requests or runs; 413 — body over 256 KB; 401 — bad signature or key;
    400 — not JSON; 202 — accepted (``accepted: false`` with a ``reason``
    when filtered out or disabled); 200 — a repeated delivery, the run it
    made; 422 — the payload did not make a valid run input.
    """
    pdef = await db.get(PipelineDef, pipeline_id)
    trig = await db.get(PipelineTrigger, trigger_id)
    if (pdef is None or pdef.room_id != room_id or pdef.archived_at is not None
            or trig is None or trig.def_id != pdef.id or trig.type != TRIGGER_WEBHOOK):
        return _reply(404, {"detail": "Not found"})
    if not pwebhooks.limiter.allow(trig.id):
        return _reply(429, {"detail": "Too many requests"}, {"Retry-After": "60"})

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > pwebhooks.MAX_BODY_BYTES:
        return _reply(413, {"detail": "The body is larger than 256 KB"})
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > pwebhooks.MAX_BODY_BYTES:
            return _reply(413, {"detail": "The body is larger than 256 KB"})
        chunks.append(chunk)
    raw = b"".join(chunks)
    headers = {k.lower(): v for k, v in request.headers.items()}

    from app.core.request_id import request_id_from_request

    secret = await pwebhooks.resolve_secret(
        db, trig, room_id,
        request_id=request_id_from_request(request),
        source_ip=request.client.host if request.client else None,
    )
    if secret is None or not pwebhooks.verify(pwebhooks.config_from(trig)["auth"], raw, headers, secret):
        await db.commit()  # keep the audit record of the key lookup
        return _reply(401, {"detail": "Invalid webhook signature"})
    # The key resolution is audited; keep that record with the delivery.
    await db.commit()

    import json

    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return _reply(400, {"detail": "The body is not JSON"})

    status_code, body = await pwebhooks.deliver(db, pdef, trig.id, payload, headers)
    extra = {"Retry-After": str(body["retry_after"])} if "retry_after" in body else None
    return _reply(status_code, body, extra)


# ---------------------------------------------------------------------------
# ChatMaster trigger proposals (core/pipelines/trigger_proposals.py)
# ---------------------------------------------------------------------------


async def _trigger_proposal(room_id: UUID, message_id: UUID, db: AsyncSession) -> Message:
    from app.core.pipelines.trigger_proposals import PIPELINE_TRIGGER_PROPOSED

    msg = await db.get(Message, message_id)
    if msg is None or msg.room_id != room_id or msg.event_type != PIPELINE_TRIGGER_PROPOSED:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return msg


@router.post("/{room_id}/pipelines/trigger-proposals/{message_id}/save")
async def save_trigger_proposal(
    room_id: UUID,
    message_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    """Create or change the trigger a ChatMaster proposed, with the same checks
    as the Triggers tab. A new webhook's key is in this response only."""
    from app.core.pipelines.proposals import PROPOSAL_PENDING, PROPOSAL_SAVED
    from app.core.pipelines.trigger_proposals import ACTION_UPDATE

    await _member(room_id, current_user, db)
    msg = await _trigger_proposal(room_id, message_id, db)
    md = dict(msg.event_metadata or {})
    if md.get("status") != PROPOSAL_PENDING:
        raise HTTPException(status_code=409, detail={
            "code": f"already_{md.get('status')}", "message": f"This proposal is already {md.get('status')}",
            "trigger_id": md.get("saved_trigger_id"),
        })
    try:
        pdef = await _def(room_id, UUID(str(md.get("pipeline_id"))), db)
    except ValueError:
        raise HTTPException(status_code=404, detail="Pipeline not found")
    changes = dict(md.get("changes") or {})
    from pydantic import ValidationError

    try:
        TriggerUpdate(**changes)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail={"message": "The proposal is not valid",
                                                      "errors": [e["msg"] for e in exc.errors()]})
    if md.get("action") == ACTION_UPDATE:
        try:
            trig = await _trigger(pdef, UUID(str(md.get("trigger_id"))), db)
        except ValueError:
            raise HTTPException(status_code=404, detail="Trigger not found")
        out = await _update_trigger(pdef, trig, TriggerUpdate(**changes), current_user, db)
    else:
        out = await _create_trigger(
            pdef, TriggerCreate(type=md.get("type") or TRIGGER_CRON, **changes), current_user, db,
            source_ip=request.client.host if request.client else None,
        )
    await _close_proposal(msg, current_user, db, status=PROPOSAL_SAVED, saved_trigger_id=out["id"])
    return out


@router.post("/{room_id}/pipelines/trigger-proposals/{message_id}/dismiss")
async def dismiss_trigger_proposal(
    room_id: UUID,
    message_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
):
    from app.core.pipelines.proposals import PROPOSAL_DISMISSED, PROPOSAL_PENDING

    await _member(room_id, current_user, db)
    msg = await _trigger_proposal(room_id, message_id, db)
    md = dict(msg.event_metadata or {})
    if md.get("status") != PROPOSAL_PENDING:
        raise HTTPException(status_code=409, detail={
            "code": f"already_{md.get('status')}", "message": f"This proposal is already {md.get('status')}",
            "trigger_id": md.get("saved_trigger_id"),
        })
    md = await _close_proposal(msg, current_user, db, status=PROPOSAL_DISMISSED)
    return {"id": str(msg.id), "status": md["status"]}
