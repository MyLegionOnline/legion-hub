"""Pipeline run engine (internal design notes E3).

A run pins one template version and turns its nodes into ordinary room tasks
(``Task.pipeline_run_id``): agent nodes become tasks for the role's agent,
approval nodes become checkpoint tasks, groups become one chain of tasks per
``for_each`` element. Tasks go through the room's usual slots (R19), auto-retry
and dependency cascade (E0); this module only adds what a template knows:

* **The room queue** (R18, R24): one active run per room; the next queued run
  (by ``queued_at``) starts when it finishes — or while it waits on a person,
  if the template sets ``release_queue_while_waiting``.
* **Materialization**: a node's tasks are written as soon as every node it
  depends on has tasks, so the board shows the graph ahead of time; a group
  fed by a node's output waits for that output; ``join: any_success`` waits
  until its predecessors settle; a node with ``when`` waits until the node
  its condition reads has settled, then runs or is ``not_taken``
  (internal design notes E1).
* **Rendering**: a node's Inputs block is filled when it is about to run
  (:func:`prepare_pipeline_task`), not when its task is written.
* **Status** derived from the tasks; run and node timeouts; node ``retries``
  on top of the room's auto-retry; approval timeouts and the 24 h reminder
  (R21); a quota stop fails the run.

Everything here is level-triggered: :func:`reconcile_pipeline_runs` runs from
the watchdog every few seconds and after a restart picks every run up from
the state of its tasks.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pipelines import landing
from app.core.pipelines import report as preport
from app.core.pipelines import spec as pspec
from app.core.pipelines.render import (
    STOP_REASON_INPUTS_TOO_LARGE,
    InputsTooLarge,
    RenderContext,
    render_prompt,
    resolve_value,
)
from app.models.pipeline import (
    RUN_ACTIVE_STATUSES,
    RUN_CANCELLED,
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_QUEUED,
    RUN_RUNNING,
    RUN_SUCCEEDED,
    RUN_TERMINAL_STATUSES,
    RUN_WAITING_REVIEW,
    PipelineDef,
    PipelineRole,
    PipelineRun,
    PipelineVersion,
)
from app.models.task import TASK_ORIGIN_PIPELINE, DispatchStatus, Task, TaskState

logger = logging.getLogger(__name__)

# Room events: chat cards (E5) and WebSocket frames for the Pipelines tab.
PIPELINE_RUN_STARTED = preport.PIPELINE_RUN_STARTED
PIPELINE_RUN_FINISHED = preport.PIPELINE_RUN_FINISHED
PIPELINE_RUN_UPDATED = preport.PIPELINE_RUN_UPDATED
PIPELINE_APPROVAL_REMINDER = "PIPELINE_APPROVAL_REMINDER"

# run.state["nodes"][key]["status"]
NODE_PENDING = "pending"            # no tasks yet
NODE_MATERIALIZED = "materialized"  # tasks written
NODE_EMPTY = "empty"                # a group with no elements — done, nothing to do
NODE_SKIPPED = "skipped"            # will not run: an upstream node did not finish
NODE_FAILED = "failed"              # could not be expanded (too many elements …)
NODE_CANCELLED = "cancelled"        # the run was cancelled before its tasks existed
NODE_NOT_TAKEN = "not_taken"        # its ``when`` was false — done, transparent to dependents

# Task.stop_reason values set here.
STOP_REASON_QUOTA = "quota"
STOP_REASON_NODE_TIMEOUT = "node_timeout"
STOP_REASON_RUN_TIMEOUT = "run_timeout"
STOP_REASON_RUN_CANCELLED = "pipeline_cancelled"
STOP_REASON_APPROVAL_TIMEOUT = "approval_timeout"
# A group child whose ``when`` was false for its copy: the task is closed as
# COMPLETED with no output, so the copy's later nodes go on (R1).
STOP_REASON_NOT_TAKEN = "not_taken"
# A failed node with one of these is not retried by the node's ``retries``.
_NO_NODE_RETRY = frozenset({
    STOP_REASON_QUOTA, STOP_REASON_INPUTS_TOO_LARGE, STOP_REASON_RUN_TIMEOUT,
    STOP_REASON_RUN_CANCELLED,
})

APPROVAL_REMINDER_AFTER = timedelta(hours=24)
# A READY node task nobody dispatched (a refused dispatch) is offered again
# after this long.
_STRANDED_AFTER = timedelta(seconds=60)

_SUCCESS_STATES = frozenset({TaskState.COMPLETED, TaskState.APPROVED})
_FINAL_STATES = frozenset({
    TaskState.COMPLETED, TaskState.CANCELLED, TaskState.REJECTED, TaskState.SKIPPED,
})


class RunInputError(ValueError):
    """The run cannot be created; ``errors`` lists why."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def _dig(value: Any, path: Iterable[str]) -> Any:
    for seg in path:
        if not isinstance(value, dict):
            return None
        value = value.get(seg)
    return value


# ---------------------------------------------------------------------------
# Task predicates
# ---------------------------------------------------------------------------


def task_succeeded(task: Task) -> bool:
    # APPROVED: a checkpoint approved before approvals landed in COMPLETED.
    return task.state in _SUCCESS_STATES


def task_not_taken(task: Task) -> bool:
    """A group child closed because its ``when`` was false for its copy."""
    return task.stop_reason == STOP_REASON_NOT_TAKEN and task_succeeded(task)


def _retries_left(task: Task, node: dict | None) -> bool:
    if node is None or node.get("type") != pspec.NODE_AGENT:
        return False
    if (task.stop_reason or "") in _NO_NODE_RETRY:
        return False
    return int(task.retry_count or 0) < int(node.get("retries") or 0)


def task_settled(task: Task, node: dict | None) -> bool:
    """True when the task will not move on its own any more."""
    if task.state in _FINAL_STATES or task_succeeded(task):
        return True
    if task.state == TaskState.CONTINUED:
        return True  # its successor (same node) carries on
    if task.state == TaskState.FAILED:
        return task.auto_retry_at is None and not _retries_left(task, node)
    return False


def _waits_on_person(task: Task) -> bool:
    if task.checkpoint_kind and task.state == TaskState.WAITING_APPROVAL:
        return task.dispatch_status == DispatchStatus.READY
    if task.state == TaskState.BLOCKED:
        return True
    if task.state == TaskState.WAITING_REVIEW:
        return True  # E4: a node whose merge into the run branch conflicted
    return task.awaiting_user_since is not None


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


async def run_tasks(run_id: UUID, db: AsyncSession) -> list[Task]:
    rows = await db.execute(
        select(Task)
        .where(Task.pipeline_run_id == run_id)
        .order_by(Task.created_at)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars().all())


async def run_spec(run: PipelineRun, db: AsyncSession) -> dict:
    version = await db.get(PipelineVersion, run.version_id)
    return (version.spec if version is not None else None) or {"nodes": []}


def _effective(tasks: Iterable[Task]) -> list[Task]:
    """Tasks that stand for a node (a CONTINUED one handed over to its successor)."""
    return [t for t in tasks if t.state != TaskState.CONTINUED]


def _tasks_for(tasks: Iterable[Task], key: str, item_index: Optional[int] = None,
               *, any_index: bool = False) -> list[Task]:
    return [
        t for t in _effective(tasks)
        if t.pipeline_node_key == key and (any_index or t.pipeline_item_index == item_index)
    ]


def _latest(tasks: list[Task]) -> Optional[Task]:
    return max(tasks, key=lambda t: t.created_at) if tasks else None


# ---------------------------------------------------------------------------
# Run creation and the room queue
# ---------------------------------------------------------------------------


async def bound_roles(def_id: UUID, db: AsyncSession) -> dict[str, Optional[UUID]]:
    rows = await db.execute(select(PipelineRole).where(PipelineRole.def_id == def_id))
    return {r.role_key: r.agent_id for r in rows.scalars().all()}


def input_errors(spec: dict, run_input: Any) -> list[str]:
    """Where *run_input* breaks the template's ``input_schema``."""
    errors: list[str] = []
    schema = spec.get("input_schema") or {"type": "object"}
    try:
        from jsonschema import Draft202012Validator

        validator = Draft202012Validator(schema)
        for e in sorted(validator.iter_errors(run_input), key=lambda e: list(e.absolute_path)):
            where = "input" + "".join(
                f"[{p}]" if isinstance(p, int) else f".{p}" for p in e.absolute_path
            )
            errors.append(f"{where}: {e.message}")
    except ImportError:  # pragma: no cover - jsonschema is a requirement
        pass
    return errors


async def check_run_preconditions(
    pdef: PipelineDef, spec: dict, run_input: Any, db: AsyncSession,
) -> dict[str, str]:
    """Validate the input and the role bindings; return role → agent id (str)."""
    from app.models.room import RoomAgentLink

    errors = input_errors(spec, run_input)

    bindings = await bound_roles(pdef.id, db)
    used = {
        n.get("role")
        for n in _all_nodes(spec)
        if n.get("type") == pspec.NODE_AGENT
    }
    room_agents = {
        row[0]
        for row in (
            await db.execute(
                select(RoomAgentLink.agent_id).where(RoomAgentLink.room_id == pdef.room_id)
            )
        ).all()
    }
    roles: dict[str, str] = {}
    for role in sorted(r for r in used if r):
        agent_id = bindings.get(role)
        if agent_id is None:
            errors.append(f"roles.{role}: no agent is assigned to this role")
        elif agent_id not in room_agents:
            errors.append(f"roles.{role}: the assigned agent is not in this room")
        else:
            roles[role] = str(agent_id)
    if errors:
        raise RunInputError(errors)
    return roles


def _all_nodes(spec: dict) -> list[dict]:
    out: list[dict] = []
    for n in spec.get("nodes") or []:
        out.append(n)
        if n.get("type") == pspec.NODE_GROUP:
            out.extend(n.get("nodes") or [])
    return out


async def create_run(
    pdef: PipelineDef,
    db: AsyncSession,
    *,
    run_input: Any,
    trigger_type: str,
    created_by: Optional[UUID] = None,
    idempotency_key: Optional[str] = None,
    trigger_payload: Optional[dict] = None,
    queued_at: Optional[datetime] = None,
) -> tuple[PipelineRun, bool]:
    """Queue a run of the template's current version; start it if the room is free.

    Returns ``(run, created)``; ``created`` is False when *idempotency_key*
    already named a run of this template (that run is returned).
    Raises :class:`RunInputError` on a bad input or an unbound role.
    *queued_at* places the run in the room queue (a schedule queues a missed
    fire at its scheduled time, R20); default now.
    """
    if idempotency_key:
        existing = (
            await db.execute(
                select(PipelineRun).where(
                    PipelineRun.def_id == pdef.id,
                    PipelineRun.idempotency_key == idempotency_key,
                )
            )
        ).scalars().first()
        if existing is not None:
            return existing, False

    version = (
        await db.execute(
            select(PipelineVersion).where(
                PipelineVersion.def_id == pdef.id,
                PipelineVersion.version == pdef.current_version,
            )
        )
    ).scalars().first()
    if version is None:
        raise RunInputError(["the template has no saved version"])
    run_input = {} if run_input is None else run_input
    roles = await check_run_preconditions(pdef, version.spec, run_input, db)

    run = PipelineRun(
        def_id=pdef.id,
        version_id=version.id,
        room_id=pdef.room_id,
        status=RUN_QUEUED,
        trigger_type=trigger_type,
        trigger_payload=trigger_payload,
        input=run_input,
        idempotency_key=idempotency_key or None,
        queued_at=queued_at or _now(),
        created_by=created_by,
        # Roles are pinned with the version: rebinding a role later does not
        # move the work of a run already queued.
        state={"roles": roles, "version": version.version, "nodes": {}},
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    logger.info("pipelines: run %s of %s queued (trigger=%s)", run.id, pdef.id, trigger_type)
    await advance_room_queue(run.room_id, db)
    await db.refresh(run)
    if run.status == RUN_QUEUED:
        await preport.broadcast_run(run, PIPELINE_RUN_UPDATED, db)
    return run, True


async def _lock_room_queue(room_id: UUID, db: AsyncSession) -> None:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"pipeline_queue:{room_id}"},
    )


def _holds_queue(run: PipelineRun, spec: dict | None) -> bool:
    if run.status not in RUN_ACTIVE_STATUSES:
        return False
    if (run.state or {}).get("waiting_human"):
        settings = pspec.settings_of(spec or {})
        if settings.get("release_queue_while_waiting"):
            return False
    return True


async def advance_room_queue(room_id: UUID, db: AsyncSession) -> Optional[PipelineRun]:
    """Start the room's next queued run if no active run holds the queue."""
    await _lock_room_queue(room_id, db)
    active = (
        await db.execute(
            select(PipelineRun).where(
                PipelineRun.room_id == room_id,
                PipelineRun.status.in_(tuple(RUN_ACTIVE_STATUSES)),
            )
        )
    ).scalars().all()
    for run in active:
        if _holds_queue(run, await run_spec(run, db)):
            await db.commit()
            return None
    nxt = (
        await db.execute(
            select(PipelineRun)
            .where(PipelineRun.room_id == room_id, PipelineRun.status == RUN_QUEUED)
            .order_by(PipelineRun.queued_at, PipelineRun.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
    ).scalars().first()
    if nxt is None:
        await db.commit()
        return None
    nxt.status = RUN_RUNNING
    nxt.started_at = _now()
    db.add(nxt)
    await db.commit()  # releases the queue lock; the run is now the active one
    await _start_run(nxt, db)
    return nxt


async def _start_run(run: PipelineRun, db: AsyncSession) -> None:
    from app.core.events import emit_event

    pdef = await db.get(PipelineDef, run.def_id)
    spec = await run_spec(run, db)
    name = pdef.name if pdef else str(run.def_id)
    await emit_event(
        room_id=run.room_id,
        event_type=PIPELINE_RUN_STARTED,
        content=f'Pipeline "{name}" started.',
        db=db,
        metadata={"pipeline_id": str(run.def_id), "pipeline_run_id": str(run.id),
                  "pipeline_name": name, "version": (run.state or {}).get("version"),
                  "trigger_type": run.trigger_type,
                  "node_count": len(pspec.top_nodes(spec))},
    )
    await preport.broadcast_run(run, PIPELINE_RUN_STARTED, db)
    refusal = await _wake_workspace(run, db)
    if refusal:
        await _fail_run(run, spec, db, error=refusal, stop_reason=STOP_REASON_QUOTA)
        return
    await _ensure_branch(run, db)
    await reconcile_run(run.id, db)


async def _ensure_branch(run: PipelineRun, db: AsyncSession) -> None:
    """E4: cut the run's branch now; a failure is retried when the first node
    task creates its own branch (``ensure_task_branch``)."""
    from app.core.room_git_flow import ensure_pipeline_branch

    try:
        await ensure_pipeline_branch(run.room_id, run, db)
        await db.commit()
    except Exception:
        logger.warning("pipelines: run %s could not cut its branch yet", run.id, exc_info=True)
        await db.rollback()
        await db.refresh(run)


async def _wake_workspace(run: PipelineRun, db: AsyncSession) -> Optional[str]:
    """R12: a run may wake the room's sleeping workspace by itself.

    Returns the refusal text when an account limit stops it; any other start
    problem is left to the agents' own tools, which wake the container too.
    """
    from app.core import work_gates
    from app.core.room_storage import room_storage_refusal

    refusal = await work_gates.work_refusal(run.room_id, db)
    if refusal is not None:
        return refusal.text
    storage = await room_storage_refusal(run.room_id, db)
    if storage is not None:
        return storage
    try:
        from app.core.workspace_lifecycle import WorkspaceStartError, ensure_workspace_started
        from app.models.room import Room

        room = await db.get(Room, run.room_id)
        try:
            await ensure_workspace_started(
                run.room_id, db, quota_owner_id=room.creator_id if room else None,
            )
        except WorkspaceStartError as exc:
            code = getattr(exc, "error_code", None)
            if code in {"quota_exceeded", "monthly_hours_exceeded"}:
                return getattr(exc, "message", None) or str(exc)
            logger.info("pipelines: run %s could not wake the workspace (%s)", run.id, code)
    except Exception:
        logger.warning("pipelines: workspace wake for run %s failed", run.id, exc_info=True)
    return None


# ---------------------------------------------------------------------------
# Materialization: nodes → tasks
# ---------------------------------------------------------------------------


def _node_status(run: PipelineRun, key: str) -> str:
    return ((run.state or {}).get("nodes") or {}).get(key, {}).get("status", NODE_PENDING)


def _set_node(state: dict, key: str, status: str, **extra: Any) -> None:
    state.setdefault("nodes", {})[key] = {"status": status, **extra}


def _resolve_dep_tasks(
    key: str, nodes: dict[str, dict], state: dict, tasks: list[Task],
    *, through_not_taken: bool = True,
) -> tuple[list[Task], bool]:
    """Tasks a node depending on *key* waits for, and whether *key* will never finish.

    An empty group and a ``not_taken`` node are transparent: their dependents
    wait on what they depend on (R1). ``through_not_taken=False`` (for
    ``join: any_success``) makes a ``not_taken`` node contribute nothing — it
    is neither a success nor a failure.
    """
    entry = (state.get("nodes") or {}).get(key, {})
    status = entry.get("status", NODE_PENDING)
    node = nodes[key]
    if status == NODE_MATERIALIZED:
        if node.get("type") == pspec.NODE_GROUP:
            child_keys = {c["key"] for c in node.get("nodes") or []}
            return [t for t in _effective(tasks) if t.pipeline_node_key in child_keys], False
        return _tasks_for(tasks, key), False
    if status == NODE_NOT_TAKEN and not through_not_taken:
        return [], False
    if status in (NODE_EMPTY, NODE_NOT_TAKEN):
        out: list[Task] = []
        bad = False
        for d in node.get("depends_on") or []:
            more, b = _resolve_dep_tasks(d, nodes, state, tasks,
                                         through_not_taken=through_not_taken)
            out.extend(more)
            bad = bad or b
        return out, bad
    return [], True


def _when_sources(
    expr: pspec.WhenExpr, nodes: dict[str, dict], state: dict, tasks: list[Task], spec: dict,
) -> tuple[str, Optional[str]]:
    """``("ready" | "wait" | "skip", reason)`` for the node a top-level ``when`` reads."""
    ref = expr.ref
    if ref.kind not in ("node", "group", "projection", "count"):
        return "ready", None  # input: known from the start
    key = ref.key or ""
    status = (state.get("nodes") or {}).get(key, {}).get("status", NODE_PENDING)
    if status in (NODE_NOT_TAKEN, NODE_EMPTY):
        return "ready", None
    if status == NODE_PENDING:
        return "wait", None
    if status != NODE_MATERIALIZED:
        return "skip", f"{key} did not finish"
    source = nodes.get(key) or {}
    if source.get("type") == pspec.NODE_GROUP:
        child_keys = {c["key"] for c in source.get("nodes") or []}
        watched = [t for t in _effective(tasks) if t.pipeline_node_key in child_keys]
    else:
        latest = _latest(_tasks_for(tasks, key))
        if latest is None:
            return "wait", None
        watched = [latest]
    if any(not task_settled(t, pspec.find_node(spec, t.pipeline_node_key or "")[0])
           for t in watched):
        return "wait", None
    if any(not task_succeeded(t) for t in watched):
        return "skip", f"{key} did not finish"
    return "ready", None


def _group_items(
    run: PipelineRun, group: dict, tasks: list[Task], spec: dict,
) -> tuple[str, Any]:
    """("wait"|"skip"|"fail"|"ok", items or reason) for a group's for_each."""
    src = pspec.for_each_source(group.get("for_each") or "")
    if src is None:
        return "fail", "for_each is not a valid reference"
    kind, skey, path = src
    if kind == "input":
        items = _dig(run.input, path)
    else:
        source = _latest(_tasks_for(tasks, skey or ""))
        if source is None:
            return "wait", None
        if not task_succeeded(source):
            if source.state in _FINAL_STATES or (
                source.state == TaskState.FAILED and source.auto_retry_at is None
                and not _retries_left(source, pspec.top_nodes(spec).get(skey or ""))
            ):
                return "skip", f"{skey} did not finish"
            return "wait", None
        items = _dig(source.output, path)
    if items is None:
        items = []
    if not isinstance(items, list):
        return "fail", f"{group.get('for_each')} is not a list"
    limit = int(group.get("max_items") or pspec.MAX_GROUP_ITEMS)
    if len(items) > limit:
        return "fail", f"{len(items)} elements, more than max_items {limit}"
    return "ok", items


def _placeholder_description(prompt: str) -> str:
    instructions = pspec.REF_RE.sub(lambda m: f"[{m.group(1).strip()}]", prompt or "").strip()
    if instructions == (prompt or "").strip():
        return instructions
    return instructions + "\n\n(The Inputs are filled in when the nodes this one depends on finish.)"


def _new_task(
    run: PipelineRun, pdef_name: str, node: dict, *,
    item_index: Optional[int], copies: Optional[int],
) -> Task:
    title = node.get("title") or node["key"]
    if item_index is not None:
        title = f"{title} #{item_index + 1}" + (f"/{copies}" if copies else "")
    title = f"{pdef_name}: {title}"[:255]
    common = dict(
        room_id=run.room_id,
        title=title,
        description=_placeholder_description(node.get("prompt") or ""),
        origin=TASK_ORIGIN_PIPELINE,
        pipeline_run_id=run.id,
        pipeline_node_key=node["key"],
        pipeline_item_index=item_index,
    )
    if node.get("type") == pspec.NODE_APPROVAL:
        return Task(
            **common,
            state=TaskState.WAITING_APPROVAL,
            checkpoint_kind="confirm",
            checkpoint_payload={
                "prompt": common["description"],
                "pipeline_run_id": str(run.id),
                "pipeline_node_key": node["key"],
                "pipeline_name": pdef_name,
            },
        )
    agent_id = ((run.state or {}).get("roles") or {}).get(node.get("role") or "")
    return Task(
        **common,
        state=TaskState.ASSIGNED,
        assigned_agent_id=UUID(agent_id) if agent_id else None,
        output_schema=node.get("output_schema"),
    )


async def _materialize(run: PipelineRun, spec: dict, tasks: list[Task], db: AsyncSession) -> list[Task]:
    """Write the tasks of every node whose upstream is known; return the new ones."""
    from app.core.task_deps import create_tasks_with_deps

    nodes = pspec.top_nodes(spec)
    state = dict(run.state or {})
    state["nodes"] = dict(state.get("nodes") or {})
    for key in nodes:
        state["nodes"].setdefault(key, {"status": NODE_PENDING})
    pdef = await db.get(PipelineDef, run.def_id)
    pdef_name = pdef.name if pdef else "pipeline"
    deps_map = {k: list(n.get("depends_on") or []) for k, n in nodes.items()}
    created: list[Task] = []

    progress = True
    while progress:
        progress = False
        for key in pspec.topo_order(deps_map):
            if state["nodes"][key]["status"] != NODE_PENDING:
                continue
            node = nodes[key]
            deps = deps_map[key]
            if any(state["nodes"][d]["status"] == NODE_PENDING for d in deps):
                continue
            any_success = node.get("join") == pspec.JOIN_ANY_SUCCESS and bool(deps)
            dep_tasks: list[Task] = []
            dep_dead = False
            for d in deps:
                more, dead = _resolve_dep_tasks(d, nodes, state, tasks + created,
                                                through_not_taken=not any_success)
                dep_tasks.extend(more)
                dep_dead = dep_dead or dead
            if any_success:
                # A not-taken predecessor is neither a success nor a failure (R1).
                real = [t for t in dep_tasks if not task_not_taken(t)]
                had_not_taken = len(real) < len(dep_tasks) or any(
                    state["nodes"][d]["status"] == NODE_NOT_TAKEN for d in deps
                )
                if any(not task_settled(t, None) for t in real):
                    continue  # wait until every predecessor settles
                ok = [t for t in real if task_succeeded(t)]
                if not ok and (real or not had_not_taken):
                    _set_node(state, key, NODE_SKIPPED, reason="no upstream node succeeded")
                    progress = True
                    continue
                dep_tasks = ok  # every predecessor not taken: run with no inputs from them
            elif dep_dead:
                _set_node(state, key, NODE_SKIPPED, reason="an upstream node did not finish")
                progress = True
                continue
            if node.get("when"):
                expr = pspec.parse_when(node["when"])
                if isinstance(expr, pspec.WhenExpr):
                    verdict, why = _when_sources(expr, nodes, state, tasks + created, spec)
                    if verdict == "wait":
                        continue
                    if verdict == "skip":
                        _set_node(state, key, NODE_SKIPPED, reason=why)
                        progress = True
                        continue
                    ctx = _context(run, spec, tasks + created, state=state)
                    if not pspec.eval_when(expr, lambda r: resolve_value(r, ctx)):
                        _set_node(state, key, NODE_NOT_TAKEN, reason=f"when {expr.text} was false")
                        progress = True
                        continue
            # Several deps can resolve to the same task (two not-taken nodes
            # over one upstream); one edge per task, or task_dependency's
            # primary key fails and the run never moves on.
            dep_ids = list(dict.fromkeys(str(t.id) for t in dep_tasks))

            triples: list[tuple[str | None, list[str], Task]] = []
            if node.get("type") == pspec.NODE_GROUP:
                verdict, items = _group_items(run, node, tasks + created, spec)
                if verdict == "wait":
                    continue
                if verdict == "skip":
                    _set_node(state, key, NODE_SKIPPED, reason=items)
                    progress = True
                    continue
                if verdict == "fail":
                    _set_node(state, key, NODE_FAILED, reason=items)
                    progress = True
                    continue
                if not items:
                    _set_node(state, key, NODE_EMPTY, items=0)
                    progress = True
                    continue
                children = {c["key"]: c for c in node.get("nodes") or []}
                child_deps = {k: list(c.get("depends_on") or []) for k, c in children.items()}
                for i in range(len(items)):
                    for ckey in pspec.topo_order(child_deps):
                        child = children[ckey]
                        task = _new_task(run, pdef_name, child, item_index=i, copies=len(items))
                        db.add(task)
                        inner = [f"{d}#{i}" for d in child_deps[ckey]]
                        triples.append((f"{ckey}#{i}", inner or list(dep_ids), task))
                _set_node(state, key, NODE_MATERIALIZED, items=len(items))
            else:
                task = _new_task(run, pdef_name, node, item_index=None, copies=None)
                db.add(task)
                triples.append((key, list(dep_ids), task))
                _set_node(state, key, NODE_MATERIALIZED)
            new = await create_tasks_with_deps(triples, db)
            created.extend(new)
            progress = True

    run.state = state
    db.add(run)
    return created


# ---------------------------------------------------------------------------
# Rendering and dispatch
# ---------------------------------------------------------------------------


def _context(
    run: PipelineRun, spec: dict, tasks: list[Task], *,
    group: Optional[dict] = None, item_index: Optional[int] = None,
    state: Optional[dict] = None,
) -> RenderContext:
    """Where references read from: a top-level node, or one copy of a group child."""
    nodes_state = ((state if state is not None else run.state) or {}).get("nodes") or {}
    sibling_keys = {c["key"] for c in (group or {}).get("nodes") or []}
    item = None
    if group is not None and item_index is not None:
        verdict, items = _group_items(run, group, tasks, spec)
        if verdict == "ok" and item_index < len(items):
            item = items[item_index]

    def node_output(key: str) -> Any:
        index = item_index if key in sibling_keys else None
        t = _latest(_tasks_for(tasks, key, index))
        return t.output if t is not None and task_succeeded(t) else None

    def not_taken(key: str) -> bool:
        if key in sibling_keys:
            t = _latest(_tasks_for(tasks, key, item_index))
            return t is not None and task_not_taken(t)
        return (nodes_state.get(key) or {}).get("status") == NODE_NOT_TAKEN

    def group_outputs(gkey: str) -> list:
        gnode = pspec.top_nodes(spec).get(gkey) or {}
        sink = pspec.group_sink(gnode)
        copies: dict[int, Any] = {}
        for t in _tasks_for(tasks, sink or "", any_index=True):
            if t.pipeline_item_index is None:
                continue
            copies[t.pipeline_item_index] = t.output if task_succeeded(t) else None
        return [{"item_index": i, "output": copies[i]} for i in sorted(copies)]

    return RenderContext(
        run_input=run.input,
        item=item,
        item_index=item_index,
        in_group=group is not None,
        node_output=node_output,
        group_outputs=group_outputs,
        not_taken=not_taken,
    )


def node_outputs(run: PipelineRun, spec: dict, tasks: list[Task]) -> dict[str, Any]:
    """Every top-level node's output as a prompt of the run would read it.

    None for a node that did not succeed or was not taken; a group gives
    ``[{"item_index", "output"}, ...]`` of its copies. Used by the chain
    trigger's event (core/pipelines/chain.py).
    """
    ctx = _context(run, spec, tasks)
    out: dict[str, Any] = {}
    for key, node in pspec.top_nodes(spec).items():
        if node.get("type") == pspec.NODE_GROUP:
            out[key] = ctx.group_outputs(key)
        elif ctx.not_taken(key):
            out[key] = None
        else:
            out[key] = ctx.node_output(key)
    return out


async def _render_context(task: Task, run: PipelineRun, spec: dict, db: AsyncSession) -> RenderContext:
    tasks = await run_tasks(run.id, db)
    _node, group = pspec.find_node(spec, task.pipeline_node_key or "")
    return _context(run, spec, tasks, group=group, item_index=task.pipeline_item_index)


async def _close_not_taken(task: Task, node: dict, db: AsyncSession) -> None:
    """A group child whose ``when`` is false for its copy: done, no output, no work.

    The copy's later nodes go on (R1): the task is COMPLETED, so its
    dependents unblock as after any finished predecessor.
    """
    from app.core.events import emit_event
    from app.core.task_deps import publish_unblocked_tasks, try_unblock_tasks

    prev = task.state
    note = f"Not taken: its condition (when {node.get('when')}) was false for this copy."
    task.state = TaskState.COMPLETED
    task.output = None
    task.stop_reason = STOP_REASON_NOT_TAKEN
    task.description = f"{task.description or ''}\n\n{note}".strip()
    if task.checkpoint_kind:
        payload = dict(task.checkpoint_payload or {})
        payload["prompt"] = task.description
        task.checkpoint_payload = payload
    task.pipeline_rendered_at = _now()
    task.updated_at = datetime.utcnow()
    db.add(task)
    await db.commit()
    await emit_event(
        room_id=task.room_id,
        event_type="TASK_STATE_CHANGED",
        content=f'Task "{task.title}" was not taken: its condition was false.',
        db=db,
        task_id=task.id,
        metadata={"task_title": task.title, "prev_state": prev.value,
                  "task_state": TaskState.COMPLETED.value,
                  "stop_reason": STOP_REASON_NOT_TAKEN},
    )
    ready = await try_unblock_tasks(task.id, db)
    await db.commit()
    await publish_unblocked_tasks(ready, task.room_id, db, source="pipeline_not_taken",
                                  unblocked_by=task.id, predecessor_title=task.title)


async def prepare_pipeline_task(task: Task, db: AsyncSession) -> bool:
    """Fill a node task's Inputs block before it runs; False if it cannot run.

    False also when a group child's ``when`` is false for its copy: the task
    is then closed as not taken (``stop_reason`` ``not_taken``).

    Called right before a pipeline task is dispatched (or, for an approval,
    before its card is shown). Idempotent. Over ``inputs_token_limit`` the
    task fails with ``inputs_too_large`` (R23) — no silent cut.
    """
    if task.pipeline_run_id is None or task.pipeline_rendered_at is not None:
        return True
    run = await db.get(PipelineRun, task.pipeline_run_id)
    if run is None:
        return True
    spec = await run_spec(run, db)
    node, group = pspec.find_node(spec, task.pipeline_node_key or "")
    if node is None:
        task.pipeline_rendered_at = _now()
        db.add(task)
        await db.flush()
        return True
    limit = int(pspec.settings_of(spec).get("inputs_token_limit") or 30_000)
    ctx = await _render_context(task, run, spec, db)
    if group is not None and node.get("when"):
        # A top-level condition was settled before the node got its task; a
        # group child's is read per copy, now that its predecessors finished.
        expr = pspec.parse_when(node["when"])
        if isinstance(expr, pspec.WhenExpr) and not pspec.eval_when(
            expr, lambda r: resolve_value(r, ctx),
        ):
            await _close_not_taken(task, node, db)
            return False
    try:
        description = render_prompt(node.get("prompt") or "", ctx, token_limit=limit)
    except InputsTooLarge as exc:
        from app.core.events import emit_event

        prev = task.state
        task.state = TaskState.FAILED
        task.stop_reason = STOP_REASON_INPUTS_TOO_LARGE
        task.updated_at = datetime.utcnow()
        db.add(task)
        await db.flush()
        await emit_event(
            room_id=task.room_id,
            event_type="TASK_STATE_CHANGED",
            content=f'Task "{task.title}" failed: {exc}',
            db=db,
            task_id=task.id,
            metadata={"task_title": task.title, "prev_state": prev.value,
                      "task_state": TaskState.FAILED.value,
                      "stop_reason": STOP_REASON_INPUTS_TOO_LARGE,
                      "inputs_tokens": exc.tokens, "inputs_token_limit": exc.limit},
        )
        return False
    task.description = description
    if task.checkpoint_kind:
        payload = dict(task.checkpoint_payload or {})
        payload["prompt"] = description
        task.checkpoint_payload = payload
    task.pipeline_rendered_at = _now()
    task.updated_at = datetime.utcnow()
    db.add(task)
    await db.flush()
    return True


async def _kick(tasks: list[Task], run: PipelineRun, db: AsyncSession) -> Optional[str]:
    """Render and start READY tasks; return a quota refusal text if one stopped them."""
    from app.core import work_gates
    from app.core.proxy_session import TaskDispatchPreflightError, request_task_dispatch
    from app.core.task_deps import emit_checkpoint_request

    for task in tasks:
        if task.dispatch_status != DispatchStatus.READY:
            continue
        if task.state not in (TaskState.ASSIGNED, TaskState.WAITING_APPROVAL):
            continue
        fresh = task.pipeline_rendered_at is None
        if not await prepare_pipeline_task(task, db):
            await db.commit()
            continue
        await db.commit()
        if task.checkpoint_kind:
            if fresh:
                await emit_checkpoint_request(task.room_id, task, db)
            continue
        if task.assigned_agent_id is None:
            continue
        try:
            await request_task_dispatch(task, task.room_id, db, source="pipeline")
        except TaskDispatchPreflightError as exc:
            refusal = await work_gates.work_refusal(task.room_id, db)
            if refusal is not None:
                return refusal.text
            from app.core.room_storage import PAUSE_REASON as STORAGE_FULL

            if exc.code == STORAGE_FULL:
                return str(exc)
            logger.info("pipelines: run %s task %s not dispatched: %s", run.id, task.id, exc.code)
            task.updated_at = datetime.utcnow()
            db.add(task)
            await db.commit()
    return None


async def _stranded(tasks: list[Task], db: AsyncSession) -> list[Task]:
    """READY node tasks that nothing is running or queueing."""
    from app.models.session.cm_agent_proxy import CmAgentProxySession
    from app.core.task_runtime import RUNTIME_IDLE

    cutoff = datetime.utcnow() - _STRANDED_AFTER
    out: list[Task] = []
    for t in tasks:
        if t.dispatch_status != DispatchStatus.READY:
            continue
        if t.checkpoint_kind:
            if t.state == TaskState.WAITING_APPROVAL and t.pipeline_rendered_at is None:
                out.append(t)
            continue
        if t.state != TaskState.ASSIGNED or t.queued_at is not None:
            continue
        if (t.runtime_state or RUNTIME_IDLE) != RUNTIME_IDLE:
            continue
        if t.pipeline_rendered_at is not None and t.updated_at and t.updated_at > cutoff:
            continue
        open_session = (
            await db.execute(
                select(CmAgentProxySession.id).where(
                    CmAgentProxySession.task_id == t.id,
                    CmAgentProxySession.closed_at.is_(None),
                ).limit(1)
            )
        ).first()
        if open_session is None:
            out.append(t)
    return out


# ---------------------------------------------------------------------------
# Stopping tasks
# ---------------------------------------------------------------------------


async def _stop_task(task: Task, state: TaskState, reason: str, db: AsyncSession) -> None:
    from app.core.events import emit_event
    from app.core.task_runtime import RUNTIME_RUNNING, RUNTIME_STOP_REQUESTED, fence_task_runtime
    from app.core.watchdog import close_open_task_sessions

    prev = task.state
    if task.runtime_state in {RUNTIME_RUNNING, RUNTIME_STOP_REQUESTED}:
        await fence_task_runtime(task, reason, db, cancel_local=True)
    task.state = state
    task.stop_reason = reason
    task.auto_retry_at = None
    task.queued_at = None
    task.queued_dispatch = None
    task.updated_at = datetime.utcnow()
    db.add(task)
    await db.commit()
    await close_open_task_sessions(
        task.id, "cancelled" if state == TaskState.CANCELLED else "error", db,
        cancel_local=True, include_dialogue=True,
    )
    await emit_event(
        room_id=task.room_id,
        event_type="TASK_STATE_CHANGED",
        content=f'Task "{task.title}": {prev.value} → {state.value} ({reason}).',
        db=db,
        task_id=task.id,
        metadata={"task_title": task.title, "prev_state": prev.value,
                  "task_state": state.value, "stop_reason": reason},
    )


async def _stop_unsettled(
    run: PipelineRun, spec: dict, db: AsyncSession, *, state: TaskState, reason: str,
) -> None:
    for task in await run_tasks(run.id, db):
        node, _g = pspec.find_node(spec, task.pipeline_node_key or "")
        if task.state == TaskState.FAILED:
            # A failed node stays failed; only a pending retry is withdrawn.
            if task.auto_retry_at is not None:
                task.auto_retry_at = None
                db.add(task)
                await db.commit()
            continue
        if task_settled(task, node):
            continue
        await _stop_task(task, state, reason, db)
    nodes_state = dict((run.state or {}).get("nodes") or {})
    for key, entry in list(nodes_state.items()):
        if entry.get("status") == NODE_PENDING:
            nodes_state[key] = {"status": NODE_CANCELLED, "reason": reason}
    run.state = {**(run.state or {}), "nodes": nodes_state}


async def _finish(run: PipelineRun, status: str, db: AsyncSession, *, error: Optional[str] = None) -> None:
    from app.core.events import emit_event

    run.status = status
    run.finished_at = _now()
    if error:
        run.error = error
    state = dict(run.state or {})
    state.pop("waiting_human", None)
    run.state = state
    db.add(run)
    await db.commit()
    pdef = await db.get(PipelineDef, run.def_id)
    name = pdef.name if pdef else str(run.def_id)
    # E5: the report is written once, when the run is terminal.
    try:
        report = await preport.build_report(run, db)
    except Exception:
        logger.exception("pipelines: report of run %s could not be built", run.id)
        await db.rollback()
        await db.refresh(run)
        report = preport.minimal_report(run, name)
    run.report = report
    db.add(run)
    await db.commit()
    await emit_event(
        room_id=run.room_id,
        event_type=PIPELINE_RUN_FINISHED,
        content=preport.finished_text(report),
        db=db,
        metadata=preport.finished_event_metadata(report),
    )
    await preport.broadcast_run(run, PIPELINE_RUN_FINISHED, db)
    logger.info("pipelines: run %s finished %s%s", run.id, status, f" ({error})" if error else "")


async def _fail_run(run: PipelineRun, spec: dict, db: AsyncSession, *, error: str, stop_reason: str) -> None:
    # A quota stop fails the unfinished nodes (the plan's "task failed,
    # stop_reason quota"); a run timeout cancels them.
    state = TaskState.FAILED if stop_reason == STOP_REASON_QUOTA else TaskState.CANCELLED
    await _stop_unsettled(run, spec, db, state=state, reason=stop_reason)
    await landing.keep_unlanded_branch(run, db)
    await _finish(run, RUN_FAILED, db, error=error)
    await advance_room_queue(run.room_id, db)


async def cancel_run(run: PipelineRun, db: AsyncSession) -> PipelineRun:
    """Cancel a queued or running run; its unfinished tasks are cancelled."""
    if run.status in RUN_TERMINAL_STATUSES:
        return run
    spec = await run_spec(run, db)
    if run.status != RUN_QUEUED:
        await _stop_unsettled(run, spec, db, state=TaskState.CANCELLED, reason=STOP_REASON_RUN_CANCELLED)
        await landing.keep_unlanded_branch(run, db)
    await _finish(run, RUN_CANCELLED, db)
    await advance_room_queue(run.room_id, db)
    await db.refresh(run)
    return run


# ---------------------------------------------------------------------------
# Reconcile
# ---------------------------------------------------------------------------


async def _open_session_started(task_id: UUID, db: AsyncSession) -> Optional[datetime]:
    from app.models.session.cm_agent_proxy import CmAgentProxySession

    value = (
        await db.execute(
            select(func.min(CmAgentProxySession.started_at)).where(
                CmAgentProxySession.task_id == task_id,
                CmAgentProxySession.closed_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    return _aware(value)


async def _node_timeouts(run: PipelineRun, spec: dict, tasks: list[Task], db: AsyncSession) -> None:
    now = _now()
    for task in _effective(tasks):
        if task.checkpoint_kind or task.state not in (TaskState.ASSIGNED, TaskState.IN_PROGRESS):
            continue
        node, _g = pspec.find_node(spec, task.pipeline_node_key or "")
        minutes = (node or {}).get("timeout_min")
        if not minutes:
            continue
        # From the start of the work (the attempt's session), not from the
        # moment it was queued for a slot.
        started = await _open_session_started(task.id, db)
        if started is None or now - started < timedelta(minutes=int(minutes)):
            continue
        logger.info("pipelines: run %s node %s timed out after %s min", run.id, task.pipeline_node_key, minutes)
        await _stop_task(task, TaskState.FAILED, STOP_REASON_NODE_TIMEOUT, db)


async def _node_retries(run: PipelineRun, spec: dict, tasks: list[Task], db: AsyncSession) -> None:
    from app.core.task_restart import TaskRestartError, restart_task

    for task in _effective(tasks):
        if task.state != TaskState.FAILED or task.auto_retry_at is not None:
            continue
        node, _g = pspec.find_node(spec, task.pipeline_node_key or "")
        if not _retries_left(task, node):
            continue
        logger.info(
            "pipelines: run %s retrying node %s (attempt %s/%s)",
            run.id, task.pipeline_node_key, int(task.retry_count or 0) + 1, node.get("retries"),
        )
        try:
            await restart_task(task, task.room_id, db, mode="retry", source="retry",
                               reason=task.stop_reason or "node_retry")
        except TaskRestartError as exc:
            logger.info("pipelines: node retry of task %s refused: %s", task.id, exc.detail)
            # Do not try again every cycle: the budget is spent on a refusal too.
            task.retry_count = int(node.get("retries") or 0)
            db.add(task)
            await db.commit()
        except Exception:
            logger.exception("pipelines: node retry of task %s failed", task.id)
            await db.rollback()


async def _approvals(run: PipelineRun, spec: dict, tasks: list[Task], db: AsyncSession) -> None:
    from app.core.events import emit_event
    from app.core.task_deps import publish_unblocked_tasks, try_unblock_tasks

    now = _now()
    state = dict(run.state or {})
    clocks = dict(state.get("approvals") or {})
    changed = False
    for task in _effective(tasks):
        if not (task.checkpoint_kind and task.state == TaskState.WAITING_APPROVAL
                and task.dispatch_status == DispatchStatus.READY):
            continue
        entry = dict(clocks.get(str(task.id)) or {})
        since = _parse_iso(entry.get("since"))
        if since is None:
            entry["since"] = _iso(now)
            clocks[str(task.id)] = entry
            changed = True
            continue
        node, _g = pspec.find_node(spec, task.pipeline_node_key or "")
        minutes = (node or {}).get("timeout_min")
        if minutes and now - since >= timedelta(minutes=int(minutes)):
            action = (node or {}).get("on_timeout")
            if action == pspec.ON_TIMEOUT_CONTINUE:
                task.state = TaskState.COMPLETED
                task.checkpoint_choice = {"decision": "approve", "by": "timeout"}
                task.updated_at = datetime.utcnow()
                db.add(task)
                await db.commit()
                await emit_event(
                    room_id=task.room_id, event_type="TASK_STATE_CHANGED",
                    content=f'Approval "{task.title}" continued automatically after {minutes} min.',
                    db=db, task_id=task.id,
                    metadata={"task_title": task.title, "prev_state": "waiting_approval",
                              "task_state": "completed", "stop_reason": STOP_REASON_APPROVAL_TIMEOUT},
                )
                ready = await try_unblock_tasks(task.id, db)
                await db.commit()
                await publish_unblocked_tasks(ready, task.room_id, db, source="pipeline_approval_timeout",
                                              unblocked_by=task.id, predecessor_title=task.title)
            else:
                await _stop_task(task, TaskState.CANCELLED, STOP_REASON_APPROVAL_TIMEOUT, db)
            continue
        if not entry.get("reminded") and now - since >= APPROVAL_REMINDER_AFTER:
            entry["reminded"] = True
            clocks[str(task.id)] = entry
            changed = True
            await emit_event(
                room_id=task.room_id, event_type=PIPELINE_APPROVAL_REMINDER,
                content=f'Pipeline approval "{task.title}" has been waiting for 24 hours.',
                db=db, task_id=task.id,
                metadata={"pipeline_run_id": str(run.id), "task_id": str(task.id),
                          "task_title": task.title},
            )
    if changed:
        state["approvals"] = clocks
        run.state = state
        db.add(run)
        await db.commit()


def _human_wait(run: PipelineRun, waiting: bool, now: datetime) -> dict:
    """Keep the time spent waiting on a person out of the run timeout."""
    state = dict(run.state or {})
    since = _parse_iso(state.get("waiting_since"))
    if waiting and since is None:
        state["waiting_since"] = _iso(now)
    elif not waiting and since is not None:
        state["waited_s"] = float(state.get("waited_s") or 0) + (now - since).total_seconds()
        state.pop("waiting_since", None)
    state["waiting_human"] = waiting
    return state


def _working_seconds(run: PipelineRun, now: datetime) -> float:
    state = run.state or {}
    started = _aware(run.started_at) or now
    waited = float(state.get("waited_s") or 0)
    since = _parse_iso(state.get("waiting_since"))
    if since is not None:
        waited += (now - since).total_seconds()
    return max(0.0, (now - started).total_seconds() - waited)


def derive_status(run: PipelineRun, spec: dict, tasks: list[Task]) -> tuple[Optional[str], bool]:
    """``(terminal status or None, waiting on a person)`` from the run's tasks."""
    nodes_state = (run.state or {}).get("nodes") or {}
    top = pspec.top_nodes(spec)
    pending = [k for k in top if nodes_state.get(k, {}).get("status", NODE_PENDING) == NODE_PENDING]
    effective = _effective(tasks)
    unsettled = []
    for t in effective:
        node, _g = pspec.find_node(spec, t.pipeline_node_key or "")
        if not task_settled(t, node):
            unsettled.append(t)
    if pending or unsettled:
        # Waiting on a person: everything that could move now needs one. Tasks
        # still held by their predecessors do not count — they wait on those.
        active = [
            t for t in unsettled
            if not (t.dispatch_status == DispatchStatus.BLOCKED and t.state != TaskState.BLOCKED)
        ]
        waiting = bool(active) and all(_waits_on_person(t) for t in active)
        return None, waiting
    bad_nodes = any(
        nodes_state.get(k, {}).get("status") in (NODE_SKIPPED, NODE_FAILED, NODE_CANCELLED)
        for k in top
    )
    succeeded = [t for t in effective if task_succeeded(t)]
    failed = [t for t in effective if not task_succeeded(t)]
    if not bad_nodes and not failed:
        return RUN_SUCCEEDED, False
    if succeeded:
        return RUN_PARTIAL, False
    return RUN_FAILED, False


async def reconcile_run(run_id: UUID, db: AsyncSession) -> Optional[PipelineRun]:
    """Advance one running run: timeouts, retries, new tasks, dispatch, status."""
    from app.core import work_gates
    from app.core.room_storage import room_storage_refusal

    run = (
        await db.execute(
            select(PipelineRun)
            .where(PipelineRun.id == run_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if run is None or run.status != RUN_RUNNING:
        await db.commit()
        return run
    spec = await run_spec(run, db)
    settings = pspec.settings_of(spec)
    now = _now()

    # A quota stop fails the run (no paid work is half-done silently).
    refusal = await work_gates.work_refusal(run.room_id, db)
    storage = None if refusal is not None else await room_storage_refusal(run.room_id, db)
    if refusal is not None or storage is not None:
        text_ = refusal.text if refusal is not None else storage
        tasks = await run_tasks(run.id, db)
        if any(not task_settled(t, pspec.find_node(spec, t.pipeline_node_key or "")[0]) for t in tasks) \
                or any(_node_status(run, k) == NODE_PENDING for k in pspec.top_nodes(spec)):
            await _fail_run(run, spec, db, error=f"Stopped by a quota: {text_}", stop_reason=STOP_REASON_QUOTA)
            return run

    timeout = settings.get("run_timeout_min")
    if timeout and _working_seconds(run, now) > int(timeout) * 60:
        await _fail_run(run, spec, db, error=f"Run timeout ({timeout} min) reached.",
                        stop_reason=STOP_REASON_RUN_TIMEOUT)
        return run

    tasks = await run_tasks(run.id, db)
    await _node_timeouts(run, spec, tasks, db)
    await _approvals(run, spec, tasks, db)
    tasks = await run_tasks(run.id, db)
    await _node_retries(run, spec, tasks, db)

    # Materialization writes tasks: one writer per run, even with several
    # workers (the lock lives until the commit below).
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"pipeline_run:{run.id}"}
    )
    await db.refresh(run)
    if run.status != RUN_RUNNING:
        await db.commit()
        return run
    tasks = await run_tasks(run.id, db)
    created = await _materialize(run, spec, tasks, db)
    await db.commit()
    if created:
        logger.info("pipelines: run %s wrote %d task(s)", run.id, len(created))
    tasks = await run_tasks(run.id, db)
    quota = await _kick(await _stranded(tasks, db), run, db)
    if quota:
        await db.refresh(run)
        await _fail_run(run, spec, db, error=f"Stopped by a quota: {quota}", stop_reason=STOP_REASON_QUOTA)
        return run

    await db.refresh(run)
    tasks = await run_tasks(run.id, db)
    status, waiting = derive_status(run, spec, tasks)
    if status is None:
        was_waiting = bool((run.state or {}).get("waiting_human"))
        run.state = _human_wait(run, waiting, now)
        db.add(run)
        await db.commit()
        await preport.broadcast_run(run, PIPELINE_RUN_UPDATED, db, tasks=tasks,
                                    only_if_changed=True)
        if waiting != was_waiting:
            # R24: a run that waits on a person may let the next one start.
            await advance_room_queue(run.room_id, db)
        return run
    # E4: every node settled — the run lands its branch (merge, review or drop).
    verdict = await landing.land_run(run, spec, status, db)
    if verdict == landing.RETRY:
        return run
    if verdict == landing.WAITING:
        await preport.broadcast_run(run, PIPELINE_RUN_UPDATED, db, tasks=tasks)
        await advance_room_queue(run.room_id, db)  # R24: may release the queue
        return run
    await _finish(run, status, db)
    await advance_room_queue(run.room_id, db)
    return run


async def resolve_review(
    run: PipelineRun, db: AsyncSession, *, decision: str, force: bool = False,
    note: Optional[str] = None,
) -> PipelineRun:
    """Approve (merge) or reject a run waiting for its final review (E4).

    Raises :class:`landing.ReviewError` when it cannot be resolved now.
    """
    status, error = await landing.resolve_run_review(
        run, db, decision=decision, force=force, note=note,
    )
    await _finish(run, status, db, error=error)
    await advance_room_queue(run.room_id, db)
    await db.refresh(run)
    return run


async def merge_run_branch(run: PipelineRun, db: AsyncSession) -> str:
    """The Git panel's merge button on a run's branch; returns the target branch.

    A run waiting for its final review is approved (never merged around the
    review); the kept branch of a finished run is merged with the quick checks.
    Raises :class:`landing.ReviewError` when nothing was merged.
    """
    from app.core.branch_reconcile import reconcile_after_git_change
    from app.core.room_git_flow import room_working_branch

    if run.status == RUN_WAITING_REVIEW:
        target = await room_working_branch(run.room_id, db)
        await resolve_review(run, db, decision="approve")
    else:
        target = await landing.merge_kept_branch(run, db)
    await reconcile_after_git_change(run.room_id, db)
    return target


async def reconcile_pipeline_runs(db: AsyncSession) -> None:
    """One engine pass over every room: running runs, then queues.

    Called from the watchdog loop; also what picks runs up after a restart.
    """
    running = (
        await db.execute(select(PipelineRun.id).where(PipelineRun.status == RUN_RUNNING))
    ).all()
    reviewing = (
        await db.execute(select(PipelineRun).where(PipelineRun.status == RUN_WAITING_REVIEW))
    ).scalars().all()
    landing.resume_review_checks(list(reviewing))
    for (run_id,) in running:
        try:
            await reconcile_run(run_id, db)
        except Exception:
            logger.exception("pipelines: reconcile of run %s failed", run_id)
            await db.rollback()
    rooms = (
        await db.execute(
            select(PipelineRun.room_id).where(PipelineRun.status == RUN_QUEUED).distinct()
        )
    ).all()
    for (room_id,) in rooms:
        try:
            await advance_room_queue(room_id, db)
        except Exception:
            logger.exception("pipelines: queue of room %s failed", room_id)
            await db.rollback()
    await db.commit()
