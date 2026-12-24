"""pipeline_* — ChatMaster builds and runs the room's pipelines.

internal design notes E7 (R13, R14). Seven ChatMaster tools in
the ``pipeline`` offer group: a ChatMaster dialogue sees them as one
``load_tools`` catalogue line each and loads them when the person talks about
pipelines. How to write a spec lives only in the ``skill-pipeline-builder``
skill, not here.

* ``pipeline_list`` / ``pipeline_get`` — what the room has, one template's
  spec, roles and recent runs, or one run's report.
* ``pipeline_validate`` — the validator the UI uses; saves nothing.
* ``pipeline_propose`` — a "Save pipeline" card in the chat; the person saves
  it (core/pipelines/proposals.py). ChatMaster never saves a template.
* ``pipeline_run`` — queue a run of a saved template (trigger ``agent``).
* ``pipeline_triggers`` — a template's schedules, webhooks and chain triggers
  ("after pipeline A ends", never a key).
* ``pipeline_trigger_propose`` — a card to create or change a schedule, a
  webhook or a chain trigger; the person applies it (core/pipelines/trigger_proposals.py).

The tools are dialogue-only (registry ``DIALOGUE_ONLY_TOOLS``): a reviewing
ChatMaster inside a task session never starts or edits pipelines.
"""
from __future__ import annotations

import json
from typing import Any, Optional
from uuid import UUID

from sqlalchemy.future import select

from app.core.tools.registry import REGISTRY, Tool, ToolContext

PIPELINE_GROUP = "pipeline"
PIPELINE_TOOL_NAMES = frozenset({
    "pipeline_list", "pipeline_get", "pipeline_validate", "pipeline_propose", "pipeline_run",
    "pipeline_triggers", "pipeline_trigger_propose",
})

_RECENT_RUNS = 5
_SPEC_TEXT_MAX = 24_000
_PREVIEW_MAX = 300


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _short(text: Any, limit: int = _PREVIEW_MAX) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _spec_arg(tool_input: dict[str, Any]) -> tuple[Any, Optional[str]]:
    spec = (tool_input or {}).get("spec")
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except ValueError as exc:
            return None, f"Error: spec is not valid JSON ({exc})."
    if not isinstance(spec, dict):
        return None, "Error: pass spec as a JSON object (input_schema, roles, settings, nodes)."
    return spec, None


def _issues(errors: list[str], warnings: list[str]) -> list[str]:
    lines: list[str] = []
    if errors:
        lines.append(f"Errors ({len(errors)}):")
        lines.extend(f"- {e}" for e in errors)
    if warnings:
        lines.append(f"Warnings ({len(warnings)}):")
        lines.extend(f"- {w}" for w in warnings)
    return lines


async def _agent_names(ctx: ToolContext) -> dict[str, str]:
    from app.core.pipelines.proposals import room_agents

    return {str(agent_id): nickname for agent_id, nickname in await room_agents(ctx.room_id, ctx.db)}


async def _role_lines(def_id: UUID, ctx: ToolContext) -> list[str]:
    from app.core.pipelines.runs import bound_roles

    names = await _agent_names(ctx)
    bound = await bound_roles(def_id, ctx.db)
    out = []
    for role, agent_id in sorted(bound.items()):
        who = f"@{names[str(agent_id)]}" if agent_id and str(agent_id) in names else (
            "an agent no longer in the room" if agent_id else "no agent assigned"
        )
        out.append(f"  {role} → {who}")
    return out


def _run_line(run: Any) -> str:
    report = run.report or {}
    bits = [f"run {run.id}", run.status, f"trigger={run.trigger_type}"]
    if run.queued_at:
        bits.append(f"queued {run.queued_at:%Y-%m-%d %H:%M} UTC")
    cost = (report.get("cost") or {}).get("usd")
    if cost:
        bits.append(f"${cost:.4f}")
    if (run.state or {}).get("waiting_human"):
        bits.append("waiting for a person")
    if run.error:
        bits.append(f"error: {_short(run.error, 160)}")
    return "  " + " · ".join(bits)


async def _session_user(ctx: ToolContext) -> Optional[UUID]:
    from app.models.session import Session

    session = await ctx.db.get(Session, ctx.session_id)
    return getattr(session, "user_id", None) if session is not None else None


async def _trigger_summary(def_id: UUID, ctx: ToolContext) -> str:
    from app.models.pipeline import TRIGGER_PIPELINE_FINISHED, TRIGGER_WEBHOOK, PipelineTrigger

    rows = (
        await ctx.db.execute(select(PipelineTrigger).where(PipelineTrigger.def_id == def_id))
    ).scalars().all()
    parts = []
    for kind, label in (("cron", "schedule"), (TRIGGER_WEBHOOK, "webhook"),
                        (TRIGGER_PIPELINE_FINISHED, "chain trigger")):
        of_kind = [t for t in rows if t.type == kind]
        if of_kind:
            on = sum(1 for t in of_kind if t.enabled)
            parts.append(f"{len(of_kind)} {label}{'s' if len(of_kind) > 1 else ''} ({on} on)")
    return ", ".join(parts)


def _condition_lines(spec: Any) -> list[str]:
    """Which steps run only when their ``when`` holds (empty without any)."""
    from app.core.pipelines.proposals import node_conditions

    conditions = node_conditions(spec)
    if not conditions:
        return []
    return ["Conditional steps (not taken when false):",
            *(f"  {c['node']} runs only when {c['when']}" for c in conditions)]


def _when(value: Any) -> str:
    return f"{value:%Y-%m-%d %H:%M} UTC" if value else "never"


class _PipelineTool(Tool):
    roles = frozenset({"cm"})
    offer_group = PIPELINE_GROUP
    requires_container = False


class PipelineListTool(_PipelineTool):
    name = "pipeline_list"
    description = (
        "List this room's saved pipelines (repeatable task graphs): name, id, version, "
        "roles and the last run, plus runs that are queued or running now."
    )
    input_schema: dict[str, Any] = {"type": "object", "properties": {}}
    mutating = False

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.models.pipeline import RUN_ACTIVE_STATUSES, RUN_QUEUED, PipelineDef, PipelineRun

        defs = (
            await ctx.db.execute(
                select(PipelineDef)
                .where(PipelineDef.room_id == ctx.room_id, PipelineDef.archived_at.is_(None))
                .order_by(PipelineDef.name)
            )
        ).scalars().all()
        names_by_id = await _agent_names(ctx)
        agents_line = (
            "Agents a role can be bound to (not the ChatMaster): "
            + (", ".join(f"@{n}" for n in sorted(names_by_id.values())) or "none — add an agent to the room first")
        )
        if not defs:
            return (
                "This room has no pipelines yet. Build one with pipeline_propose "
                "(load the skill-pipeline-builder skill first).\n" + agents_line
            )
        lines = [agents_line, f"Pipelines in this room ({len(defs)}):"]
        names = {p.id: p.name for p in defs}
        for pdef in defs:
            last = (
                await ctx.db.execute(
                    select(PipelineRun)
                    .where(PipelineRun.def_id == pdef.id)
                    .order_by(PipelineRun.queued_at.desc())
                    .limit(1)
                )
            ).scalars().first()
            head = f"- {pdef.name} (id {pdef.id}, v{pdef.current_version})"
            if pdef.description:
                head += f": {_short(pdef.description, 160)}"
            lines.append(head)
            lines.extend(await _role_lines(pdef.id, ctx))
            lines.append(_run_line(last) if last else "  never run")
            summary = await _trigger_summary(pdef.id, ctx)
            if summary:
                lines.append(f"  triggers: {summary} (pipeline_triggers for details)")
        active = (
            await ctx.db.execute(
                select(PipelineRun)
                .where(
                    PipelineRun.room_id == ctx.room_id,
                    PipelineRun.status.in_([RUN_QUEUED, *RUN_ACTIVE_STATUSES]),
                )
                .order_by(PipelineRun.queued_at)
            )
        ).scalars().all()
        if active:
            lines.append("Queue of the room (one run at a time):")
            for run in active:
                lines.append(f"{_run_line(run)} · {names.get(run.def_id, run.def_id)}")
        return "\n".join(lines)


class PipelineGetTool(_PipelineTool):
    name = "pipeline_get"
    description = (
        "Read one pipeline of this room: its current spec (JSON), role bindings and recent "
        "runs; or, with run_id, one run's status and per-node report."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "pipeline": {"type": "string", "description": "Pipeline id or exact name (see pipeline_list)."},
            "run_id": {"type": "string", "description": "A run id, to read that run's report instead."},
        },
    }
    mutating = False

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.core.pipelines.proposals import find_pipeline
        from app.core.pipelines.spec import validate_spec
        from app.models.pipeline import PipelineRun, PipelineVersion

        run_ref = str((tool_input or {}).get("run_id") or "").strip()
        if run_ref:
            try:
                run = await ctx.db.get(PipelineRun, UUID(run_ref))
            except ValueError:
                run = None
            if run is None or run.room_id != ctx.room_id:
                return f"Error: no run {run_ref!r} in this room."
            return await self._run_text(run, ctx)

        pdef = await find_pipeline(ctx.room_id, (tool_input or {}).get("pipeline"), ctx.db)
        if pdef is None:
            return "Error: pass pipeline=<id or exact name> of a pipeline in this room (see pipeline_list)."
        version = (
            await ctx.db.execute(
                select(PipelineVersion).where(
                    PipelineVersion.def_id == pdef.id,
                    PipelineVersion.version == pdef.current_version,
                )
            )
        ).scalars().first()
        spec = version.spec if version is not None else {}
        spec_text = json.dumps(spec, ensure_ascii=False, indent=1)
        if len(spec_text) > _SPEC_TEXT_MAX:
            spec_text = _json(spec)
        if len(spec_text) > _SPEC_TEXT_MAX:
            spec_text = spec_text[:_SPEC_TEXT_MAX] + "\n[...spec truncated]"
        lines = [
            f"Pipeline {pdef.name} (id {pdef.id}), version {pdef.current_version}",
        ]
        if pdef.description:
            lines.append(f"Description: {pdef.description}")
        lines.append("Roles:")
        lines.extend(await _role_lines(pdef.id, ctx) or ["  (none)"])
        lines.extend(_condition_lines(spec))
        warnings = validate_spec(spec).warnings
        if warnings:
            lines.append("Validator warnings:")
            lines.extend(f"- {w}" for w in warnings)
        runs = (
            await ctx.db.execute(
                select(PipelineRun)
                .where(PipelineRun.def_id == pdef.id)
                .order_by(PipelineRun.queued_at.desc())
                .limit(_RECENT_RUNS)
            )
        ).scalars().all()
        lines.append("Recent runs:" if runs else "Never run.")
        lines.extend(_run_line(r) for r in runs)
        lines.append("Spec:")
        lines.append(spec_text)
        return "\n".join(lines)

    @staticmethod
    async def _run_text(run: Any, ctx: ToolContext) -> str:
        from app.core.pipelines import report as preport
        from app.models.pipeline import PipelineDef

        pdef = await ctx.db.get(PipelineDef, run.def_id)
        report = run.report
        if not report:
            # Not finished yet: the same envelope, built from the tasks as they stand.
            report = await preport.build_report(run, ctx.db)
        lines = [
            f"Run {run.id} of {pdef.name if pdef else run.def_id} "
            f"(v{(run.state or {}).get('version')}): {run.status}",
            f"Trigger: {run.trigger_type}. Input: {_short(_json(run.input), 600)}",
        ]
        if (run.state or {}).get("waiting_human"):
            lines.append("Waiting for a person (an approval, a blocked task or the final review).")
        cost = report.get("cost") or {}
        if cost:
            lines.append(f"Cost so far: ${cost.get('usd', 0):.4f}, {cost.get('tokens', 0)} tokens.")
        if report.get("git"):
            lines.append(f"Git: {_json(report['git'])}")
        if run.error:
            lines.append(f"Error: {run.error}")
        lines.append("Nodes:")
        for row in report.get("nodes") or []:
            label = row.get("key") + (f" #{row['item'] + 1}" if row.get("item") is not None else "")
            text = f"- {label}: {row.get('status')}"
            if row.get("status") == "not_taken" and not row.get("reason"):
                text += " (its when condition was false; nothing ran)"
            if row.get("reason"):
                text += f" ({row['reason']})"
            if row.get("task_id"):
                text += f" · task {row['task_id']}"
            if row.get("output_preview"):
                text += f" · output: {_short(row['output_preview'])}"
            lines.append(text)
        return "\n".join(lines)


class PipelineValidateTool(_PipelineTool):
    name = "pipeline_validate"
    description = (
        "Check a pipeline spec with the validator the UI uses and list errors and warnings "
        "by path (including each step's 'when' condition); saves nothing."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "spec": {"type": "object", "description": "The pipeline spec: input_schema, roles, settings, nodes."},
        },
        "required": ["spec"],
    }
    mutating = False

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.core.pipelines.spec import validate_spec

        spec, error = _spec_arg(tool_input)
        if error:
            return error
        result = validate_spec(spec)
        if result.ok:
            head = "The spec is valid."
            roles = sorted((result.spec or {}).get("roles") or {})
            if roles:
                head += " Roles to bind: " + ", ".join(roles) + "."
            return "\n".join([head, *_condition_lines(result.spec), *_issues([], result.warnings)])
        return "\n".join(["Error: the spec is not valid. Fix every error and validate again.",
                          *_issues(result.errors, result.warnings)])


class PipelineProposeTool(_PipelineTool):
    name = "pipeline_propose"
    description = (
        "Show the person a 'Save pipeline' card with the spec (steps with a 'when' condition "
        "are marked as conditional); they bind roles and save it. "
        "Pass pipeline=<id or name> to propose a new version of an existing pipeline. "
        "You cannot save a pipeline yourself."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Short name of the pipeline (optional when changing one)."},
            "description": {"type": "string", "description": "One or two sentences: what it does and when to run it."},
            "spec": {"type": "object", "description": "The pipeline spec: input_schema, roles, settings, nodes."},
            "roles": {
                "type": "object",
                "description": "Suggested agent per role: {role: agent nickname}. The person can change it.",
                "additionalProperties": {"type": "string"},
            },
            "pipeline": {"type": "string", "description": "Id or name of the pipeline this changes; omit for a new one."},
        },
        "required": ["spec"],
    }
    mutating = True

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.core.pipelines.proposals import propose

        spec, error = _spec_arg(tool_input)
        if error:
            return error
        result = await propose(
            room_id=ctx.room_id,
            session_id=ctx.session_id,
            spec=spec,
            name=(tool_input or {}).get("name"),
            description=(tool_input or {}).get("description") or "",
            roles=(tool_input or {}).get("roles"),
            pipeline=(tool_input or {}).get("pipeline"),
            db=ctx.db,
        )
        if not result.ok:
            return "\n".join(["Error: nothing was proposed. Fix these and call pipeline_propose again.",
                              *_issues(result.errors, result.warnings)])
        md = result.metadata
        names = await _agent_names(ctx)
        roles = ", ".join(
            f"{role} → @{names[agent]}" if agent and agent in names else f"{role} → (to assign)"
            for role, agent in sorted((md.get("roles") or {}).items())
        )
        lines = [
            f"The 'Save pipeline' card for {md['name']!r} is in the chat"
            + (f" (it would become v{(md.get('base_version') or 0) + 1})" if md.get("pipeline_id") else "")
            + ". Nothing is saved until the person presses Save; tell them what it does and "
            "what to check. Do not propose it again unless they ask for changes.",
        ]
        if roles:
            lines.append(f"Suggested roles: {roles}.")
        lines.extend(_condition_lines(md.get("spec")))
        lines.extend(_issues([], result.warnings))
        return "\n".join(lines)


class PipelineRunTool(_PipelineTool):
    name = "pipeline_run"
    description = (
        "Start a run of a saved pipeline of this room with an input that matches its "
        "input_schema; the run is queued behind any run already going in this room."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "pipeline": {"type": "string", "description": "Pipeline id or exact name (see pipeline_list)."},
            "input": {"type": "object", "description": "The run input, matching the pipeline's input_schema."},
            "idempotency_key": {
                "type": "string",
                "description": "Optional: the same key never starts a second run of this pipeline.",
            },
        },
        "required": ["pipeline"],
    }
    mutating = True

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.core.pipelines import runs as engine
        from app.core.pipelines.proposals import find_pipeline
        from app.models.pipeline import RUN_QUEUED, TRIGGER_AGENT

        pdef = await find_pipeline(ctx.room_id, (tool_input or {}).get("pipeline"), ctx.db)
        if pdef is None:
            return "Error: pass pipeline=<id or exact name> of a saved pipeline in this room (see pipeline_list)."
        run_input = (tool_input or {}).get("input")
        if isinstance(run_input, str):
            try:
                run_input = json.loads(run_input) if run_input.strip() else {}
            except ValueError as exc:
                return f"Error: input is not valid JSON ({exc})."
        key = str((tool_input or {}).get("idempotency_key") or "").strip()[:200] or None
        try:
            run, created = await engine.create_run(
                pdef, ctx.db,
                run_input=run_input,
                trigger_type=TRIGGER_AGENT,
                created_by=await _session_user(ctx),
                idempotency_key=key,
            )
        except engine.RunInputError as exc:
            return "\n".join([
                "Error: the run did not start. Fix the input, or ask the person to assign the "
                "missing roles in the Pipelines tab:",
                *(f"- {e}" for e in exc.errors),
            ])
        if not created:
            return f"A run with this idempotency_key already exists: run {run.id}, {run.status}. No new run."
        where = (
            "It is queued behind the run already going in this room."
            if run.status == RUN_QUEUED else f"Status: {run.status}."
        )
        return (
            f"Run {run.id} of {pdef.name} v{(run.state or {}).get('version')} started. {where} "
            "Its progress and result appear in the chat and in the Pipelines tab; you do not "
            "need to poll it. Read its report later with pipeline_get(run_id=...) if asked."
        )


class PipelineTriggersTool(_PipelineTool):
    name = "pipeline_triggers"
    description = (
        "List one pipeline's triggers: schedules (cron, time zone, next runs, input), "
        "webhooks (URL path, filter, input map, delivery id, last delivery) and chain triggers "
        "(runs after another pipeline ends), plus the pipelines this one starts when it ends. "
        "Keys are never shown."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "pipeline": {"type": "string", "description": "Pipeline id or exact name (see pipeline_list)."},
        },
        "required": ["pipeline"],
    }
    mutating = False

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.core.pipelines import chain as pchain
        from app.core.pipelines import triggers as ptriggers
        from app.core.pipelines import webhooks as pwebhooks
        from app.core.pipelines.proposals import find_pipeline
        from app.models.pipeline import TRIGGER_PIPELINE_FINISHED, TRIGGER_WEBHOOK, PipelineDef, PipelineTrigger

        pdef = await find_pipeline(ctx.room_id, (tool_input or {}).get("pipeline"), ctx.db)
        if pdef is None:
            return "Error: pass pipeline=<id or exact name> of a pipeline in this room (see pipeline_list)."
        rows = (
            await ctx.db.execute(
                select(PipelineTrigger).where(PipelineTrigger.def_id == pdef.id)
                .order_by(PipelineTrigger.created_at)
            )
        ).scalars().all()
        from app.core.pipelines.trigger_proposals import user_timezone

        # A new schedule, or one whose cron changes, takes the person's zone
        # at apply time, not the zone stored on the old schedule.
        tz_note = ("A new schedule, or a changed cron, uses the person's time zone "
                   f"{await user_timezone(ctx.db, await _session_user(ctx), ctx.room_id)} "
                   "(Settings → Profile); write times in it.")
        nexts = (await pchain.downstream(ctx.db, ctx.room_id)).get(pdef.id) or []
        next_line = ("When it ends it starts: " + "; ".join(
            f"{n['pipeline_name']!r} on {'/'.join(n['statuses'])} ({'on' if n['enabled'] else 'off'})"
            for n in nexts)) if nexts else ""
        if not rows:
            return "\n".join(x for x in (
                f"Pipeline {pdef.name} has no schedules, webhooks or chain triggers. Propose one with "
                "pipeline_trigger_propose; it starts runs without a person, so ask first.",
                next_line, tz_note) if x)
        lines = [f"Triggers of pipeline {pdef.name} ({len(rows)}):"]
        for t in rows:
            state = "on" if t.enabled else "off"
            if t.type == TRIGGER_PIPELINE_FINISHED:
                config = pchain.config_from(t)
                source_id = pchain._uuid(config["source_pipeline_id"])
                source = await ctx.db.get(PipelineDef, source_id) if source_id else None
                if source is not None and source.room_id != pdef.room_id:
                    source = None
                lines.append(f"- chain trigger {t.id} ({state}) "
                             f"{pchain.describe(config, source.name if source else None)} → this pipeline")
                if source is None:
                    lines.append("  its source pipeline no longer exists: it starts nothing")
                elif source.archived_at is not None:
                    lines.append("  its source pipeline is archived: it starts nothing until restored")
                if config["filters"]:
                    lines.append("  filter: " + _json(config["filters"]))
                if config["input_map"]:
                    lines.append("  input_map: " + _json(config["input_map"]))
                if config["input"]:
                    lines.append("  fixed input: " + _short(_json(config["input"]), 400))
                last = (t.cursor or {}).get("last_event")
                if last:
                    lines.append(f"  last event {last.get('at')}: {last.get('result')}"
                                 + (f" ({_short(str(last.get('detail')), 200)})" if last.get("detail") else ""))
            elif t.type == TRIGGER_WEBHOOK:
                w = pwebhooks.webhook_out(t, pdef.room_id)
                lines.append(f"- webhook {t.id} ({state}) POST {w['path']}")
                lines.append(f"  auth={w['auth']}, at most {w['max_runs_per_hour']} runs/hour"
                             + (f", delivery id at {w['idempotency_path']}" if w["idempotency_path"] else ""))
                if w["filters"]:
                    lines.append("  filter: " + _json(w["filters"]))
                if w["input_map"]:
                    lines.append("  input_map: " + _json(w["input_map"]))
                if w["input"]:
                    lines.append("  fixed input: " + _short(_json(w["input"]), 400))
                last = w.get("last_delivery")
                if last:
                    lines.append(f"  last delivery {last.get('at')}: {last.get('result')}")
            else:
                c = ptriggers.trigger_out(t)
                lines.append(f"- schedule {t.id} ({state}) {ptriggers.schedule_text(t.config or {})} "
                             f"in {c['timezone']}")
                if t.enabled and not c["next_fires"] and c.get("rule"):
                    lines.append("  the rule has ended (its end date passed): it fires no more")
                lines.append("  input: " + _short(_json(c["input"]), 400))
                if c["next_fires"]:
                    lines.append("  next (UTC): " + ", ".join(c["next_fires"][:3]))
                if c.get("last_skip"):
                    lines.append(f"  last skipped slot: {c['last_skip'].get('scheduled_at')}")
            lines.append(f"  last run started: {_when(t.last_fired_at)}"
                         + (f" (run {t.last_run_id})" if t.last_run_id else ""))
            if t.last_error:
                lines.append(f"  last error: {_short(t.last_error, 300)}")
        if next_line:
            lines.append(next_line)
        lines.append(tz_note)
        return "\n".join(lines)


class PipelineTriggerProposeTool(_PipelineTool):
    name = "pipeline_trigger_propose"
    description = (
        "Show the person a card to add a schedule (type='cron'), a webhook (type='webhook') or a "
        "chain trigger (type='pipeline_finished': run this pipeline after another one ends) to a "
        "pipeline, or, with trigger_id, to change or turn one on/off. Nothing changes until they "
        "apply it; a new webhook's key is shown to them, never to you."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "pipeline": {"type": "string", "description": "Pipeline id or exact name."},
            "type": {"type": "string", "enum": ["cron", "webhook", "pipeline_finished"],
                     "description": "For a new trigger."},
            "trigger_id": {"type": "string", "description": "An existing trigger to change (see pipeline_triggers)."},
            "cron": {"type": "string", "description": "Schedule: five cron fields in the person's time zone, at least 5 minutes apart. Or give 'rule' instead."},
            "rule": {
                "type": "object",
                "description": (
                    "Schedule as a calendar rule, in the person's time zone, instead of cron — for what cron "
                    "cannot say: a step counted from a start date (every 2 weeks, every 3 days), the n-th or "
                    "last weekday of a month, the last working day, an end date or a number of runs. "
                    "{freq: hourly|daily|weekly|monthly, interval: N, times: ['09:00'] (not hourly), "
                    "minute: 0-59 and window: {from:'09:00', to:'18:00'} (hourly), weekdays: ['MO','TU',...] "
                    "(required for weekly; a filter for hourly/daily), monthly: {days:[1,15,-1]} | "
                    "{nth: 1-4|-1, weekday:'FR'} | {last_workday: true}, start: 'YYYY-MM-DD' (default today; "
                    "anchors the step), until: 'YYYY-MM-DD' or count: N}. "
                    "Example, every second Tuesday at 10: {freq:'weekly', interval:2, weekdays:['TU'], times:['10:00']}."
                ),
            },
            "source_pipeline": {"type": "string", "description": (
                "pipeline_finished: id or exact name of the pipeline after which this one runs "
                "(same room, not this one, no loop).")},
            "statuses": {"type": "array", "items": {"type": "string", "enum": [
                "succeeded", "partial", "failed", "cancelled"]},
                "description": "pipeline_finished: which ends of the source count; default ['succeeded']."},
            "input": {"type": "object", "description": "Run input (schedule), or the fixed part of it (webhook, pipeline_finished)."},
            "enabled": {"type": "boolean"},
            "auth": {"type": "string", "enum": ["hmac", "token"], "description": "Webhook: signature (default) or key in a header."},
            "filters": {
                "type": "array",
                "description": ("Webhook / pipeline_finished: conditions that must all hold, "
                                "[{path, op: eq|in|exists|regex, value}]."),
                "items": {"type": "object"},
            },
            "input_map": {
                "type": "object",
                "description": ("Run input field -> path. Webhook: payload path ($ = whole payload, "
                                "$headers.<name>). pipeline_finished: outputs.<step>.<field> or "
                                "run.status / run.nodes_by_key.<step>.status of the source run."),
                "additionalProperties": {"type": "string"},
            },
            "idempotency_path": {"type": "string", "description": "Webhook: path of the delivery id, e.g. $headers.X-GitHub-Delivery."},
            "max_runs_per_hour": {"type": "integer", "description": "Webhook: 1-120, default 30; pipeline_finished: default 20."},
            "note": {"type": "string", "description": "One sentence for the card: why this trigger."},
        },
        "required": ["pipeline"],
    }
    mutating = True

    async def execute(self, ctx: ToolContext, tool_input: dict[str, Any]) -> str:
        from app.core.pipelines.trigger_proposals import propose_trigger

        args = dict(tool_input or {})
        for key in ("input", "filters", "input_map", "statuses"):
            if isinstance(args.get(key), str):
                try:
                    args[key] = json.loads(args[key]) if args[key].strip() else None
                except ValueError as exc:
                    return f"Error: {key} is not valid JSON ({exc})."
        result = await propose_trigger(
            room_id=ctx.room_id, session_id=ctx.session_id,
            user_id=await _session_user(ctx), args=args, db=ctx.db,
        )
        if not result.ok:
            return "\n".join(["Error: nothing was proposed. Fix these and call pipeline_trigger_propose again.",
                              *(f"- {e}" for e in result.errors)])
        md = result.metadata
        from app.core.pipelines import chain as pchain
        from app.core.pipelines.trigger_proposals import WHAT

        what = WHAT.get(md["type"], md["type"])
        head = (f"The card to {'change the' if md['action'] == 'update' else 'add a'} {what} of "
                f"{md['pipeline_name']!r} is in the chat. Nothing changes until the person applies it.")
        lines = [head]
        if md["type"] == "cron":
            sched = (f"rule '{md['rule_text']}'" if md.get("rule_text") else f"'{md['cron']}'")
            lines.append(f"Schedule {sched} in {md['timezone']}; next runs (UTC): "
                         + ", ".join(md["next_fires"][:3]) + ".")
            lines.append("Each run is paid work started without a person; say so.")
        elif md["type"] == "pipeline_finished":
            chain = md["chain"]
            lines.append(f"It runs {md['pipeline_name']!r} "
                         f"{pchain.describe(chain, chain.get('source_pipeline_name'))}; "
                         "runs of the source that ended before it is saved start nothing.")
            lines.append("Each run it starts is paid work started without a person; say so.")
        elif md["action"] == "create":
            lines.append("When they create it, the card shows the URL and the key once (not to you). "
                         "Tell them to put both into the sending system.")
        return "\n".join(lines)


for _tool in (PipelineListTool(), PipelineGetTool(), PipelineValidateTool(),
              PipelineProposeTool(), PipelineRunTool(), PipelineTriggersTool(),
              PipelineTriggerProposeTool()):
    REGISTRY.register(_tool)
