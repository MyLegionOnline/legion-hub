"""Run report and room notifications (internal design notes E5).

* :func:`build_report` — the one envelope every pipeline writes into
  ``pipeline_run.report`` when a run reaches a terminal status: one short row
  per node copy (status, task, attempts, duration, cost, an output preview of
  at most 2 KB — R23), the nodes that never got tasks, the failures, the
  totals. The full ``output`` stays in ``Task.output`` (``GET`` the task).
* :func:`finished_event_metadata` — what the chat card of a finished run
  shows (R6), cut from the report.
* :func:`broadcast_run` — the WebSocket stream the Pipelines tab follows:
  ``PIPELINE_RUN_STARTED`` / ``PIPELINE_RUN_UPDATED`` / ``PIPELINE_RUN_FINISHED``
  as ``{"type": "pipeline_run", ...}`` frames. Started and finished runs also
  leave a chat message (``emit_event``); updates do not.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pipelines import spec as pspec
from app.models.pipeline import PipelineDef, PipelineRun, PipelineVersion
from app.models.task import Task, TaskState

logger = logging.getLogger(__name__)

REPORT_SCHEMA = 1

# WebSocket frame type and its events.
WS_TYPE = "pipeline_run"
PIPELINE_RUN_STARTED = "PIPELINE_RUN_STARTED"
PIPELINE_RUN_UPDATED = "PIPELINE_RUN_UPDATED"
PIPELINE_RUN_FINISHED = "PIPELINE_RUN_FINISHED"

# R23: an output preview in the report is at most 2 KB.
PREVIEW_MAX_BYTES = 2048
# How many failures the chat card lists (the report keeps them all).
CARD_MAX_FAILURES = 5

_OK_STATES = frozenset({TaskState.COMPLETED.value, TaskState.APPROVED.value})
# run.state["nodes"][key]["status"] values that mean "did not run".
_BAD_NODE_STATUSES = frozenset({"skipped", "failed", "cancelled"})
# A node whose ``when`` was false: done, nothing to do, not a failure.
NOT_TAKEN = "not_taken"


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: Optional[datetime]) -> Optional[str]:
    value = _aware(value)
    return value.isoformat() if value is not None else None


def _seconds(start: Optional[datetime], end: Optional[datetime]) -> Optional[int]:
    start, end = _aware(start), _aware(end)
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds()))


def output_preview(value: Any, limit: int = PREVIEW_MAX_BYTES) -> tuple[Optional[str], bool]:
    """Compact JSON of an output cut to *limit* UTF-8 bytes; ``(text, truncated)``."""
    if value is None:
        return None, False
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        text = str(value)
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    marker = "…"
    cut = raw[: limit - len(marker.encode("utf-8"))].decode("utf-8", errors="ignore")
    return cut + marker, True


# ---------------------------------------------------------------------------
# Cost of the run's tasks (the sessions that worked on them)
# ---------------------------------------------------------------------------


async def task_costs(task_ids: list[UUID], db: AsyncSession) -> dict[UUID, dict]:
    """Per task: ``usd``, ``tokens`` and the first/last session time.

    Same sources as the Sessions tab (Session cost pricing): both sides of the
    task's ChatMaster ↔ agent sessions and the agent's sub-steps.
    """
    from app.models.session.agent_subtask import AgentSubtaskSession
    from app.models.session.cm_agent_proxy import CmAgentProxySession

    out: dict[UUID, dict] = {}
    if not task_ids:
        return out
    for cls in (CmAgentProxySession, AgentSubtaskSession):
        rows = await db.execute(
            select(
                cls.task_id,
                func.coalesce(func.sum(cls.cost_usd), 0),
                func.coalesce(func.sum(cls.tokens_in + cls.tokens_out), 0),
                func.min(cls.started_at),
                func.max(cls.closed_at),
            )
            .where(cls.task_id.in_(task_ids))
            .group_by(cls.task_id)
        )
        for task_id, usd, tokens, started, closed in rows.all():
            entry = out.setdefault(task_id, {"usd": Decimal("0"), "tokens": 0,
                                             "started": None, "closed": None})
            entry["usd"] += Decimal(str(usd or 0))
            entry["tokens"] += int(tokens or 0)
            started, closed = _aware(started), _aware(closed)
            if started is not None and (entry["started"] is None or started < entry["started"]):
                entry["started"] = started
            if closed is not None and (entry["closed"] is None or closed > entry["closed"]):
                entry["closed"] = closed
    return out


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _node_order(spec: dict) -> dict[str, tuple[int, Optional[str]]]:
    """Node key → (position in the spec, its group key or None)."""
    order: dict[str, tuple[int, Optional[str]]] = {}
    i = 0
    for node in spec.get("nodes") or []:
        order[node["key"]] = (i, None)
        i += 1
        if node.get("type") == pspec.NODE_GROUP:
            for child in node.get("nodes") or []:
                order[child["key"]] = (i, node["key"])
                i += 1
    return order


def _not_taken(task: Task) -> bool:
    # A group child closed because its ``when`` was false for the copy (runs.py).
    return task.stop_reason == NOT_TAKEN and task.state.value in _OK_STATES


def _reason(task: Task) -> Optional[str]:
    if _not_taken(task):
        return None
    if task.state == TaskState.SKIPPED:
        return task.stop_reason or "dependency_failed"
    if task.state.value in _OK_STATES:
        return None
    return task.stop_reason or task.pause_reason


Positioned = tuple[int, int, dict]  # (spec position, copy index, row)


def _node_rows(
    spec: dict, tasks: list[Task], costs: dict[UUID, dict],
) -> list[Positioned]:
    order = _node_order(spec)
    by_copy: dict[tuple[str, Optional[int]], list[Task]] = {}
    for t in tasks:
        by_copy.setdefault((t.pipeline_node_key or "", t.pipeline_item_index), []).append(t)

    rows: list[Positioned] = []
    for (key, item), chain in by_copy.items():
        # A CONTINUED task handed its work to a successor of the same node:
        # the latest non-continued task stands for the copy, the cost is the
        # whole chain's.
        live = [t for t in chain if t.state != TaskState.CONTINUED] or chain
        task = max(live, key=lambda t: t.created_at)
        usd = Decimal("0")
        tokens = 0
        started: Optional[datetime] = None
        closed: Optional[datetime] = None
        for t in chain:
            c = costs.get(t.id)
            if not c:
                continue
            usd += c["usd"]
            tokens += c["tokens"]
            if c["started"] is not None and (started is None or c["started"] < started):
                started = c["started"]
            if c["closed"] is not None and (closed is None or c["closed"] > closed):
                closed = c["closed"]
        preview, truncated = output_preview(task.output)
        pos, group = order.get(key, (len(order), None))
        row: dict[str, Any] = {
            "key": key,
            "group": group,
            "item": item,
            "task_id": str(task.id),
            "title": task.title,
            "type": pspec.NODE_APPROVAL if task.checkpoint_kind else pspec.NODE_AGENT,
            "status": NOT_TAKEN if _not_taken(task) else task.state.value,
            "reason": _reason(task),
            "attempts": 1 + int(task.retry_count or 0) + int(task.auto_retry_count or 0),
            "duration_s": _seconds(started, closed),
            "cost_usd": float(round(usd, 6)),
            "tokens": tokens,
            "output_preview": preview,
            "output_truncated": truncated,
        }
        if task.checkpoint_kind and task.checkpoint_choice:
            row["decision"] = (task.checkpoint_choice or {}).get("decision")
        rows.append((pos, item if item is not None else -1, row))
    return rows


def _untasked_rows(spec: dict, state: dict, tasks: Iterable[Task]) -> list[Positioned]:
    """Top-level nodes (and groups) that never got tasks: skipped, failed, empty."""
    order = _node_order(spec)
    with_tasks = {t.pipeline_node_key for t in tasks}
    rows: list[Positioned] = []
    for key, node in pspec.top_nodes(spec).items():
        entry = (state.get("nodes") or {}).get(key) or {}
        status = entry.get("status")
        if status in (None, "materialized") or key in with_tasks:
            continue
        rows.append((order.get(key, (len(order), None))[0], -1, {
            "key": key,
            "group": None,
            "item": None,
            "task_id": None,
            "title": node.get("title") or key,
            "type": node.get("type") or pspec.NODE_AGENT,
            "status": status,
            "reason": entry.get("reason"),
            "attempts": 0,
            "duration_s": None,
            "cost_usd": 0.0,
            "tokens": 0,
            "output_preview": None,
            "output_truncated": False,
        }))
    return rows


def _is_failure(row: dict) -> bool:
    return row["status"] not in _OK_STATES and row["status"] not in (
        "empty", "pending", "materialized", NOT_TAKEN,
    )


async def build_report(
    run: PipelineRun, db: AsyncSession, *, spec: Optional[dict] = None,
    tasks: Optional[list[Task]] = None,
) -> dict:
    """The report envelope of *run* as it stands (normally a terminal run)."""
    if spec is None:
        version = await db.get(PipelineVersion, run.version_id)
        spec = (version.spec if version is not None else None) or {"nodes": []}
    if tasks is None:
        tasks = list(
            (
                await db.execute(
                    select(Task).where(Task.pipeline_run_id == run.id).order_by(Task.created_at)
                )
            ).scalars().all()
        )
    pdef = await db.get(PipelineDef, run.def_id)
    state = run.state or {}
    costs = await task_costs([t.id for t in tasks], db)

    positioned = _node_rows(spec, tasks, costs) + _untasked_rows(spec, state, tasks)
    positioned.sort(key=lambda x: (x[0], x[1]))
    node_rows = [row for _pos, _item, row in positioned]

    counts: dict[str, int] = {}
    for row in node_rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    failures = [
        {k: row[k] for k in ("key", "item", "task_id", "title", "status", "reason")}
        for row in node_rows if _is_failure(row)
    ]
    usd = sum(Decimal(str(r["cost_usd"])) for r in node_rows)
    tokens = sum(int(r["tokens"]) for r in node_rows)
    git = state.get("git") or {}
    review = state.get("review") or {}
    return {
        "schema": REPORT_SCHEMA,
        "pipeline": pdef.name if pdef is not None else None,
        "pipeline_id": str(run.def_id),
        "run_id": str(run.id),
        "version": state.get("version"),
        "status": run.status,
        "trigger": {"type": run.trigger_type,
                    "by": str(run.created_by) if run.created_by else None},
        "queued_at": _iso(run.queued_at),
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "duration_s": _seconds(run.started_at, run.finished_at),
        "nodes": node_rows,
        "counts": counts,
        "failures": failures,
        "cost": {"usd": float(round(usd, 6)), "tokens": tokens},
        "git": {k: git.get(k) for k in ("status", "merge_commit", "target") if git.get(k)} or None,
        "review": ({"decision": review.get("decision"), "note": review.get("note")}
                   if review.get("decision") else None),
        "branch": run.run_branch,
        "error": run.error,
    }


def minimal_report(run: PipelineRun, name: Optional[str]) -> dict:
    """What is written when the full report could not be built."""
    return {
        "schema": REPORT_SCHEMA, "pipeline": name, "pipeline_id": str(run.def_id),
        "run_id": str(run.id), "version": (run.state or {}).get("version"),
        "status": run.status,
        "trigger": {"type": run.trigger_type,
                    "by": str(run.created_by) if run.created_by else None},
        "queued_at": _iso(run.queued_at), "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "duration_s": _seconds(run.started_at, run.finished_at),
        "nodes": [], "counts": {}, "failures": [], "cost": {"usd": 0.0, "tokens": 0},
        "git": None, "review": None, "branch": run.run_branch, "error": run.error,
        "incomplete": True,
    }


def finished_event_metadata(report: dict) -> dict:
    """Metadata of the PIPELINE_RUN_FINISHED chat card (cut from the report)."""
    failures = report.get("failures") or []
    return {
        "pipeline_id": report.get("pipeline_id"),
        "pipeline_run_id": report.get("run_id"),
        "pipeline_name": report.get("pipeline"),
        "version": report.get("version"),
        "status": report.get("status"),
        "trigger_type": (report.get("trigger") or {}).get("type"),
        "duration_s": report.get("duration_s"),
        "cost_usd": (report.get("cost") or {}).get("usd"),
        "tokens": (report.get("cost") or {}).get("tokens"),
        "counts": report.get("counts") or {},
        "node_count": len(report.get("nodes") or []),
        "failures": failures[:CARD_MAX_FAILURES],
        "failures_total": len(failures),
        "git_status": (report.get("git") or {}).get("status"),
        "branch": report.get("branch"),
        "error": report.get("error"),
    }


def finished_text(report: dict) -> str:
    """Plain-text line of a finished run (clients without the card, logs)."""
    name = report.get("pipeline") or report.get("pipeline_id")
    parts = [f'Pipeline "{name}" finished: {report.get("status")}.']
    duration = report.get("duration_s")
    if duration is not None:
        parts.append(f"Duration {duration // 60} min {duration % 60} s.")
    counts = report.get("counts") or {}
    not_taken = int(counts.get(NOT_TAKEN) or 0)
    if not_taken:
        done = sum(int(counts.get(s) or 0) for s in _OK_STATES)
        parts.append(f"{done}/{len(report.get('nodes') or [])} nodes done · "
                     f"{not_taken} not taken.")
    usd = (report.get("cost") or {}).get("usd")
    if usd:
        parts.append(f"Cost ${usd:.4f}.")
    for f in (report.get("failures") or [])[:CARD_MAX_FAILURES]:
        item = f" #{f['item'] + 1}" if f.get("item") is not None else ""
        why = f" ({f['reason']})" if f.get("reason") else ""
        parts.append(f"{f['key']}{item}: {f['status']}{why}.")
    if report.get("error"):
        parts.append(str(report["error"]))
    return " ".join(parts)


# ---------------------------------------------------------------------------
# WebSocket stream for the Pipelines tab
# ---------------------------------------------------------------------------


def run_summary(run: PipelineRun, *, name: Optional[str] = None,
                tasks: Optional[Iterable[Task]] = None) -> dict:
    state = run.state or {}
    summary: dict[str, Any] = {
        "id": str(run.id),
        "pipeline_id": str(run.def_id),
        "pipeline_name": name,
        "version": state.get("version"),
        "status": run.status,
        "waiting_human": bool(state.get("waiting_human")),
        "trigger_type": run.trigger_type,
        "queued_at": _iso(run.queued_at),
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "nodes": {k: (v or {}).get("status") for k, v in (state.get("nodes") or {}).items()},
        "review_stage": (state.get("review") or {}).get("stage"),
        "error": run.error,
    }
    if tasks is not None:
        counts: dict[str, int] = {}
        for t in tasks:
            if t.state == TaskState.CONTINUED:
                continue
            counts[t.state.value] = counts.get(t.state.value, 0) + 1
        summary["task_counts"] = counts
    return summary


# Last UPDATED fingerprint per run, so the reconcile loop (every 5 s) only
# sends a frame when something the tab shows changed. In-process: a second
# worker or a restart sends one extra frame, which the tab tolerates.
_LAST_SENT: dict[UUID, str] = {}


def _fingerprint(summary: dict) -> str:
    keep = {k: v for k, v in summary.items() if k not in ("queued_at",)}
    return json.dumps(keep, sort_keys=True, default=str)


async def broadcast_run(
    run: PipelineRun, event: str, db: AsyncSession, *,
    tasks: Optional[Iterable[Task]] = None, only_if_changed: bool = False,
) -> bool:
    """Send one ``pipeline_run`` frame to the room; True if it was sent."""
    try:
        from app.websockets.manager import manager

        pdef = await db.get(PipelineDef, run.def_id)
        summary = run_summary(run, name=pdef.name if pdef else None, tasks=tasks)
        fp = _fingerprint(summary)
        if only_if_changed and _LAST_SENT.get(run.id) == fp:
            return False
        if event == PIPELINE_RUN_FINISHED:
            _LAST_SENT.pop(run.id, None)
        else:
            _LAST_SENT[run.id] = fp
        await manager.broadcast(
            {"type": WS_TYPE, "event_type": event, "room_id": str(run.room_id), "run": summary},
            run.room_id,
        )
        return True
    except Exception as exc:  # a tab refresh must never break the engine
        logger.debug("pipelines: broadcast of run %s failed: %s", run.id, exc)
        return False


__all__ = [
    "build_report", "minimal_report", "finished_event_metadata", "finished_text",
    "broadcast_run", "run_summary", "output_preview", "task_costs",
    "PIPELINE_RUN_STARTED", "PIPELINE_RUN_UPDATED", "PIPELINE_RUN_FINISHED", "WS_TYPE",
]
