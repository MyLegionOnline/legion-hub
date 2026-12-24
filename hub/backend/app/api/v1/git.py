"""
Git integration API endpoints.

POST /api/v1/rooms/{room_id}/git/webhook  — receive GitHub/GitLab push webhook
POST /api/v1/rooms/{room_id}/git/sync     — manual full sync (fetch from remote)
POST /api/v1/rooms/{room_id}/git/push     — push workspace repo to remote

Stage 6 of internal design notes: the workspace volume is the
single source of truth. These endpoints drive the real git repo on the
workspace volume through ``workspaced`` (``git fetch`` / ``git push``). The
token is resolved Hub-side from the secret store and handed to
``workspaced`` for one operation only — it never reaches a user container,
because ``workspaced`` runs git on the host (``git_ops.py``), not inside
``ws-*``.

Room.git_config must be configured before calling these endpoints:
{
  "provider": "github" | "gitlab",
  "repo_url": "https://github.com/user/project",
  "branch": "main",
  "access_token": "ghp_..."
}
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Literal, Optional
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from app.api import deps
from app.core import remote_divergence
from app.core import workspaced_client as wsd
from app.core.divergence_review import DivergenceReviewError
from app.core.events import emit_event
from app.core.git_sync import (
    adopt_remote_repository,
    fetch_workspace_from_git,
    import_pulled_services,
    push_workspace_to_git,
    refresh_services_after_pull,
)
from app.core.userfiles_policy import apply_userfiles_policy
from app.core.git_webhook import verify_git_webhook_signature
from app.core.request_id import request_id_from_request
from app.core.room_git_flow import (
    get_flow_config,
    is_non_fast_forward as _is_non_fast_forward,
    goal_branch_name,
    session_branch_name,
    task_branch_name,
    SESSION_BRANCH_PREFIX,
    TASK_BRANCH_PREFIX,
    GOAL_BRANCH_PREFIX,
    PIPELINE_BRANCH_PREFIX,
)
from app.core.secrets.runtime import binding_id_from_config, legacy_secret_value, resolve_for_use
from app.core.secrets.service import SecretResourceAccessDenied
from app.core.secrets.store import SecretAccessDenied, SecretUnavailable
from app.models.secret import SecretPurpose, SecretResourceType
from app.db.session import engine, get_session
from app.models.goal import RoomGoal
from app.models.message import Message
from app.models.promotion import Promotion
from app.models.remote_divergence import OPEN_REMOTE_DIVERGENCE, RemoteDivergence
from app.models.room import Room, RoomUserLink
from app.models.session.base import Session as SessionRow
from app.models.task import Task, TaskState
from app.models.user import User

router = APIRouter()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# internal design notes Stage 2 — GET /rooms/{id}/git/state
# ---------------------------------------------------------------------------

_ACTIVE_TASK_STATES = {
    TaskState.ASSIGNED, TaskState.IN_PROGRESS,
    TaskState.PAUSING, TaskState.PAUSED, TaskState.RESUMING,
    TaskState.WAITING_REVIEW, TaskState.BLOCKED, TaskState.FAILED,
}
_TERMINAL_TASK_STATES = {
    TaskState.COMPLETED, TaskState.CANCELLED, TaskState.CONTINUED, TaskState.SKIPPED,
}
# An agent is (or is about to be) writing commits onto the task branch — it must
# not be pulled out from under it by a hand delete.
_RUNNING_TASK_STATES = {TaskState.IN_PROGRESS, TaskState.PAUSING, TaskState.RESUMING}


def _task_state_enum(task: Task) -> Optional[TaskState]:
    state = task.state
    if isinstance(state, TaskState):
        return state
    try:
        return TaskState(state)
    except ValueError:
        return None


class GitEntityOut(BaseModel):
    type: str        # task | goal | session | pipeline_run
    id: str
    title: str
    state: Optional[str] = None


class BranchNodeOut(BaseModel):
    name: str
    kind: str        # main | dev | task | session | goal | pipeline | other
    base: Optional[str] = None
    merged: Optional[bool] = None
    ahead: Optional[int] = None
    behind: Optional[int] = None
    entity: Optional[GitEntityOut] = None
    ci_status: Optional[str] = None
    risk: Optional[str] = None
    action: str = "none"   # none | merge | promote | return_to_review
    # internal design notes Stage 0 — task branch could not be refreshed
    # against its moved base; the "Divergence review" button is offered.
    diverged: bool = False
    divergence_state: Optional[str] = None  # detected | reviewing | reviewed | resolved
    # internal design notes E6 — conflict | checks_failed.
    divergence_kind: Optional[str] = None
    # A resolved divergence retired this branch (folded in / superseded / discarded).
    # The tree hides it the same way it hides a merged branch.
    retired: bool = False
    # The user may discard this branch from the Git panel (tag-backup + delete).
    # False for the release/working branch, for a branch a live session is
    # committing onto, and for a task branch whose agent is running right now.
    can_delete: bool = False
    # internal design notes E1 — the recorded base does not
    # resolve in git (ahead/behind/merged unknown); the panel says "base deleted".
    base_missing: bool = False
    children: list["BranchNodeOut"] = []


BranchNodeOut.model_rebuild()


class GitConnectionOut(BaseModel):
    repo_url: Optional[str] = None
    branch: Optional[str] = None
    provider: Optional[str] = None
    adopted_at: Optional[str] = None
    first_pushed_at: Optional[str] = None
    ahead: Optional[int] = None
    behind: Optional[int] = None
    ci_provider: str = "none"
    # internal design notes Stage 4 — a remote/index collision pauses private
    # uploads until the user fixes the repository and rechecks it.
    userfiles_policy: str = "ready"
    userfiles_policy_conflict: bool = False
    userfiles_policy_paths: list[str] = []


class GitFlowOut(BaseModel):
    working_branch: str
    release_branch: str
    promote_policy: str
    # internal design notes Stage 5 — against the last
    # fetched remote `main` (a Pull or a publication fetches it; no network
    # here): commits it has that the working branch / the local `main` lack.
    # None when the room has no remote or never fetched `main`.
    release_remote_ahead: Optional[int] = None
    release_local_behind: Optional[int] = None


class GitGateOut(BaseModel):
    kind: str        # goal_review | promotion | remote_divergence
    id: str
    title: str
    branch: str
    ci_status: Optional[str] = None
    diff_stat: Optional[str] = None
    can_publish: bool = False
    pr_url: Optional[str] = None
    state: Optional[str] = None
    conflict_files: list[str] = []


class GitStateOut(BaseModel):
    connection: GitConnectionOut
    flow: GitFlowOut
    branches: list[BranchNodeOut]
    gates: list[GitGateOut]


def _branch_kind(name: str, working_branch: str, release_branch: str) -> str:
    if name == release_branch:
        return "main"
    if name == working_branch:
        return "dev"
    if name.startswith(TASK_BRANCH_PREFIX):
        return "task"
    if name.startswith(SESSION_BRANCH_PREFIX):
        return "session"
    if name.startswith(GOAL_BRANCH_PREFIX):
        return "goal"
    if name.startswith(PIPELINE_BRANCH_PREFIX):
        return "pipeline"
    return "other"


def _task_action(task: Task, merged: Optional[bool]) -> str:
    state = task.state
    if isinstance(state, str):
        try:
            state = TaskState(state)
        except ValueError:
            return "none"
    # A resolved divergence retired this branch on purpose (folded in, superseded
    # by a rework task, or discarded) — never offer to reopen it.
    if getattr(task, "divergence_state", None) == "resolved":
        return "none"
    if state == TaskState.WAITING_REVIEW:
        return "merge"
    if merged is False:
        # A COMPLETED task whose branch never landed (old completion, a merge
        # that silently failed, a manual finish): offer a direct fold into the
        # base — review already happened, no need to reopen it.
        if state == TaskState.COMPLETED:
            return "merge"
        # CANCELLED / CONTINUED with commits still outstanding: back to Gate 1.
        if state in _TERMINAL_TASK_STATES:
            return "return_to_review"
    return "none"


async def build_git_state(room_id: UUID, db: AsyncSession) -> GitStateOut:
    """Assemble the full git state for a room in one pass.

    Graceful degradation: workspaced unavailable → branches=[], connection from DB.
    """
    room = await db.get(Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    cfg = get_flow_config(room)
    gc: dict[str, Any] = room.git_config or {}

    # ── Load entities ──────────────────────────────────────────────────────
    tasks: list[Task] = (await db.execute(
        select(Task).where(Task.room_id == room_id, Task.branch_name.isnot(None))
    )).scalars().all()

    goals: list[RoomGoal] = (await db.execute(
        select(RoomGoal).where(RoomGoal.room_id == room_id)
    )).scalars().all()
    goal_map: dict[str, RoomGoal] = {str(g.id): g for g in goals}

    live_sessions: list[SessionRow] = (await db.execute(
        select(SessionRow).where(
            SessionRow.room_id == room_id,
            SessionRow.closed_at.is_(None),
        )
    )).scalars().all()

    # internal design notes E4: a run's node tasks branch off the run's branch.
    run_ids = {t.pipeline_run_id for t in tasks if getattr(t, "pipeline_run_id", None)}
    run_branches: dict[str, str] = {}
    if run_ids:
        from app.models.pipeline import PipelineRun

        run_branches = {
            str(rid): rb for rid, rb in (await db.execute(
                select(PipelineRun.id, PipelineRun.run_branch).where(
                    PipelineRun.id.in_(run_ids), PipelineRun.run_branch.isnot(None),
                )
            )).all()
        }

    # ── Build bases map ────────────────────────────────────────────────────
    bases: dict[str, str] = {cfg.working_branch: cfg.release_branch}
    for goal in goals:
        if goal.branch_name:
            bases[goal.branch_name] = cfg.working_branch
    for rb in run_branches.values():
        bases[rb] = cfg.working_branch
    for task in tasks:
        if task.branch_name:
            goal_branch = None
            if task.pipeline_run_id and str(task.pipeline_run_id) in run_branches:
                goal_branch = run_branches[str(task.pipeline_run_id)]
            elif task.goal_id and str(task.goal_id) in goal_map:
                g = goal_map[str(task.goal_id)]
                goal_branch = g.branch_name
            bases[task.branch_name] = goal_branch or cfg.working_branch
    for sess in live_sessions:
        sb = session_branch_name(sess.id)
        bases[sb] = cfg.working_branch

    # ── Workspaced branch list (graceful) ──────────────────────────────────
    wsd_branches = await wsd.list_workspace_branches(str(room_id), bases)
    # A session branch outlives its session (closed dialogue, orphaned work):
    # it is always cut from working_branch, so measure it against that too —
    # otherwise it has no ahead/merged and no way back into dev.
    # A pipeline run's branch before any node task has its own branch is cut
    # from working_branch too.
    orphan_session_branches = [
        b["name"] for b in wsd_branches
        if b["name"].startswith((SESSION_BRANCH_PREFIX, PIPELINE_BRANCH_PREFIX))
        and b["name"] not in bases
    ]
    for name in orphan_session_branches:
        bases[name] = cfg.working_branch
    # internal design notes E1 — a base that is gone (the goal
    # branch was deleted, goal.branch_name still names it) is no base: measure
    # the branch against working_branch, where its work went or goes next.
    existing_names = {b["name"] for b in wsd_branches}
    rebased = [
        name for name, base in bases.items()
        if existing_names
        and base not in existing_names
        and base not in (cfg.working_branch, cfg.release_branch)
    ]
    for name in rebased:
        bases[name] = cfg.working_branch
    if orphan_session_branches or rebased:
        wsd_branches = await wsd.list_workspace_branches(str(room_id), bases)
    branch_info: dict[str, dict] = {b["name"]: b for b in wsd_branches}

    run_by_branch: dict[str, Any] = {}
    pipeline_names = [n for n in branch_info if n.startswith(PIPELINE_BRANCH_PREFIX)]
    if pipeline_names:
        from app.models.pipeline import PipelineRun

        run_by_branch = {r.run_branch: r for r in (await db.execute(
            select(PipelineRun).where(
                PipelineRun.room_id == room_id, PipelineRun.run_branch.in_(pipeline_names),
            )
        )).scalars().all()}

    # ── Remote ahead/behind (for connection header) ────────────────────────
    remote_ab: Optional[dict] = None
    if gc.get("repo_url"):
        try:
            remote_ab = await wsd.git_ahead_behind_remote_workspace(
                str(room_id), cfg.working_branch
            )
        except Exception:
            pass

    release_remote: Optional[dict] = None
    if gc.get("repo_url"):
        release_remote = await wsd.git_release_remote_status(str(room_id), cfg.working_branch)

    # ── Open gates ────────────────────────────────────────────────────────
    open_promo: Optional[Promotion] = (await db.execute(
        select(Promotion)
        .where(Promotion.room_id == room_id, Promotion.state == "waiting_review")
        .order_by(Promotion.created_at.desc())
        .limit(1)
    )).scalars().first()

    goal_reviews: list[RoomGoal] = (await db.execute(
        select(RoomGoal).where(
            RoomGoal.room_id == room_id,
            RoomGoal.review_state == "waiting_review",
        )
    )).scalars().all()

    remote_divergences = (await db.execute(
        select(RemoteDivergence)
        .where(RemoteDivergence.room_id == room_id, OPEN_REMOTE_DIVERGENCE)
        .order_by(RemoteDivergence.branch)
    )).scalars().all()

    # ── Entity lookup dicts ───────────────────────────────────────────────
    task_by_branch: dict[str, Task] = {t.branch_name: t for t in tasks if t.branch_name}
    goal_by_branch: dict[str, RoomGoal] = {g.branch_name: g for g in goals if g.branch_name}
    session_id_set: set[str] = {str(s.id) for s in live_sessions}

    # ── Build branch nodes ────────────────────────────────────────────────
    def _make_node(name: str) -> BranchNodeOut:
        info = branch_info.get(name, {})
        kind = _branch_kind(name, cfg.working_branch, cfg.release_branch)
        merged = info.get("merged")
        ahead = info.get("ahead")
        behind_val = info.get("behind")
        base = info.get("base") or bases.get(name)
        base_missing = bool(info.get("base_missing"))

        entity: Optional[GitEntityOut] = None
        ci_st: Optional[str] = None
        risk_val: Optional[str] = None
        action = "none"
        diverged = False
        retired = False
        divergence_state: Optional[str] = None
        divergence_kind: Optional[str] = None
        # Anything but the two protected branches may be discarded by hand; the
        # per-kind blocks below take that back while work on it is live.
        can_delete = kind not in ("main", "dev")

        if kind == "task" and name in task_by_branch:
            t = task_by_branch[name]
            state_str = t.state.value if isinstance(t.state, TaskState) else str(t.state)
            entity = GitEntityOut(type="task", id=str(t.id), title=t.title or "", state=state_str)
            ci_st = t.ci_status
            risk_val = t.risk
            action = _task_action(t, merged)
            ds = getattr(t, "divergence_state", None)
            divergence_state = ds if isinstance(ds, str) else None
            dk = getattr(t, "divergence_kind", None)
            divergence_kind = dk if isinstance(dk, str) else None
            # internal design notes E2 — git has the last word: a
            # branch already in its base is not diverged, whatever the DB still says
            # (the reconciliation closes the record on its next pass).
            if divergence_state in ("detected", "reviewing", "reviewed") and merged is not True:
                diverged = True
            if divergence_state == "resolved":
                retired = True
            if _task_state_enum(t) in _RUNNING_TASK_STATES:
                can_delete = False

        elif kind == "goal" and name in goal_by_branch:
            g = goal_by_branch[name]
            state_str = g.status.value if hasattr(g.status, "value") else str(g.status)
            entity = GitEntityOut(type="goal", id=str(g.id), title=g.title or "", state=state_str)
            # internal design notes E3 — goal → working branch
            # conflict: the same review button as a task branch.
            gds = getattr(g, "divergence_state", None)
            divergence_state = gds if isinstance(gds, str) else None
            gdk = getattr(g, "divergence_kind", None)
            divergence_kind = gdk if isinstance(gdk, str) else None
            if divergence_state in ("detected", "reviewing", "reviewed") and merged is not True:
                diverged = True
            if g.review_state == "waiting_review":
                action = "merge"  # goal → dev via review/resolve endpoint (also in gates[])
            elif (
                merged is False
                and g.review_state not in ("testing", "waiting_review")
                and str(getattr(g.status, "value", g.status)) == "completed"
            ):
                # Finished goal whose Stage 5 gate never opened (old goal, or a
                # fail-open completion) → direct fold, mirrors the COMPLETED
                # task shortcut. Frontend routes to .../goals/{gid}/merge-branch.
                action = "merge"

        elif kind == "session":
            raw_id = name[len(SESSION_BRANCH_PREFIX):]
            if raw_id in session_id_set:
                entity = GitEntityOut(type="session", id=raw_id, title="", state="live")
                # no action — badge only
                can_delete = False  # a live session is committing onto it
            elif merged is False:
                # Orphaned work of a closed dialogue that never became a task:
                # fold it straight into its base like any other loose branch.
                action = "merge"

        elif kind == "dev":
            # promote action when dev is ahead of main (open gate or pending work)
            if open_promo or (ahead is not None and ahead > 0):
                action = "promote"

        elif kind == "pipeline":
            from app.models.pipeline import RUN_TERMINAL_STATUSES, RUN_WAITING_REVIEW

            run = run_by_branch.get(name)
            if run is None:
                # The run's record is gone: a loose branch.
                if merged is False:
                    action = "merge"
            else:
                # No title: the branch name already carries the pipeline and the run.
                entity = GitEntityOut(type="pipeline_run", id=str(run.id), title="", state=run.status)
                if run.status == RUN_WAITING_REVIEW:
                    review = (run.state or {}).get("review") or {}
                    ci_st = review.get("ci_status")
                    # The button approves the final review, once its checks are in.
                    if review.get("stage") == "waiting":
                        action = "merge"
                elif run.status in RUN_TERMINAL_STATUSES and merged is False:
                    # A cancelled, failed or rejected run keeps its branch: the
                    # person decides whether its work goes in.
                    action = "merge"
                if run.status not in RUN_TERMINAL_STATUSES:
                    can_delete = False

        elif kind == "other" and merged is False:
            action = "merge"

        return BranchNodeOut(
            name=name,
            kind=kind,
            base=base,
            merged=merged,
            ahead=ahead,
            behind=behind_val,
            entity=entity,
            ci_status=ci_st,
            risk=risk_val,
            action=action,
            diverged=diverged,
            divergence_state=divergence_state,
            divergence_kind=divergence_kind if diverged else None,
            retired=retired,
            can_delete=can_delete,
            base_missing=base_missing,
        )

    # Collect all branch names: wsd result + virtual main/dev even if no wsd
    all_names: set[str] = {b["name"] for b in wsd_branches}
    all_names.add(cfg.release_branch)
    all_names.add(cfg.working_branch)

    nodes: dict[str, BranchNodeOut] = {n: _make_node(n) for n in all_names}

    # ── Tree assembly: parent → children ──────────────────────────────────
    # child_base maps branch name → parent name
    def _parent(name: str) -> Optional[str]:
        if name == cfg.release_branch:
            return None
        if name == cfg.working_branch:
            return cfg.release_branch
        b = bases.get(name) or branch_info.get(name, {}).get("base")
        return b

    roots: list[BranchNodeOut] = []
    for name, node in nodes.items():
        parent_name = _parent(name)
        if parent_name and parent_name in nodes:
            nodes[parent_name].children.append(node)
        else:
            roots.append(node)

    # put release_branch first in roots
    roots.sort(key=lambda n: (n.name != cfg.release_branch, n.name))

    # ── Gates ─────────────────────────────────────────────────────────────
    gates: list[GitGateOut] = []

    for g in goal_reviews:
        if not g.branch_name:
            continue
        gates.append(GitGateOut(
            kind="goal_review",
            id=str(g.id),
            title=g.title or "",
            branch=g.branch_name,
            ci_status=g.review_ci_status,
            can_publish=True,
        ))

    if open_promo:
        gates.append(GitGateOut(
            kind="promotion",
            id=str(open_promo.id),
            title=f"{open_promo.from_branch} → {open_promo.to_branch}",
            branch=open_promo.from_branch,
            ci_status=open_promo.ci_status,
            diff_stat=open_promo.diff_stat or None,
            can_publish=bool(gc.get("repo_url")),
            pr_url=open_promo.pr_url,
        ))

    for divergence in remote_divergences:
        gates.append(GitGateOut(
            kind="remote_divergence",
            id=str(divergence.id),
            title="Pull conflict",
            branch=divergence.branch,
            state=divergence.state,
            conflict_files=divergence.conflict_files,
        ))

    # ── Connection ────────────────────────────────────────────────────────
    connection = GitConnectionOut(
        repo_url=gc.get("repo_url"),
        branch=gc.get("branch"),
        provider=gc.get("provider"),
        adopted_at=gc.get("adopted_at"),
        first_pushed_at=gc.get("first_pushed_at"),
        ahead=remote_ab.get("ahead") if remote_ab else None,
        behind=remote_ab.get("behind") if remote_ab else None,
        ci_provider=cfg.ci_provider,
        userfiles_policy=str(gc.get("userfiles_policy") or "ready"),
        userfiles_policy_conflict=gc.get("userfiles_policy") == "conflict",
        userfiles_policy_paths=list(gc.get("userfiles_policy_paths") or []),
    )

    return GitStateOut(
        connection=connection,
        flow=GitFlowOut(
            working_branch=cfg.working_branch,
            release_branch=cfg.release_branch,
            promote_policy=cfg.promote_policy,
            release_remote_ahead=(release_remote or {}).get("working_behind"),
            release_local_behind=(release_remote or {}).get("main_behind"),
        ),
        branches=roots,
        gates=gates,
    )


async def _get_room_with_git(room_id: UUID, db: AsyncSession) -> Room:
    room = await db.get(Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    if not room.git_config or not room.git_config.get("repo_url"):
        raise HTTPException(
            status_code=422,
            detail="Room has no git_config. Set repo_url via PUT /rooms/{id}.",
        )
    return room


async def _verify_membership(room_id: UUID, user: User, db: AsyncSession) -> None:
    res = await db.execute(
        select(RoomUserLink).where(
            RoomUserLink.room_id == room_id,
            RoomUserLink.user_id == user.id,
        )
    )
    if not res.scalar_one_or_none():
        raise HTTPException(status_code=403, detail="Not a room member")


async def _resolve_git_access_token(
    room: Room,
    user: User,
    request: Request,
    db: AsyncSession,
):
    """Resolve a room Git token for one Hub-side provider operation."""

    config = room.git_config or {}
    binding_id = binding_id_from_config(config, "access_token_secret_binding_id")
    if binding_id is None:
        return legacy_secret_value(config, "access_token")
    return await resolve_for_use(
        db=db,
        # Membership was checked by the caller, while the room credential is
        # owned by the binding creator.  Using the member here would make a
        # migrated shared-room binding inaccessible to every non-creator.
        owner_id=room.creator_id,
        resource_type=SecretResourceType.ROOM,
        resource_id=room.id,
        purpose=SecretPurpose.GIT_HTTPS,
        binding_id=binding_id,
        request_id=request_id_from_request(request),
        source_ip=request.client.host if request.client else None,
    )


def _map_workspaced_error(exc: Exception) -> HTTPException:
    """Translate workspaced HTTP/network errors into FastAPI exceptions.

    Mirrors the mapping in ``workspace_files.py``: a 4xx from workspaced is
    surfaced as-is (it carries a meaningful status — 404 for a missing
    repo, 409 for a sync precondition), other HTTP failures become 502,
    and a network failure becomes 503.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if 400 <= code < 500:
            return HTTPException(
                status_code=code,
                detail=f"workspaced error: {exc.response.text}",
            )
        return HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"workspaced error: {exc.response.text}",
        )
    if isinstance(exc, httpx.RequestError):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"workspaced unreachable: {exc}",
        )
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=f"workspaced error: {exc}",
    )


# A branch whose whole tree is one of these (or empty) is the synthetic
# ``git_init`` start — no real content to publish.
_EMPTY_TREE_PATHS = {".gitignore"}


async def _branch_has_content(room_id: UUID, branch: str) -> bool:
    """True if ``branch`` on the workspace volume carries real tracked files.

    Used by ``git_push`` to refuse publishing an empty branch over a live
    remote (internal design notes §4.1): a user who has just bound an
    existing repository and hits "push" on ``main`` before the first
    ``dev → main`` promotion would otherwise clobber the remote with the
    synthetic empty tree. The check is tied to the branch that is *actually*
    being pushed, not HEAD, so pushing ``dev`` (which the agents have worked
    on) from a room whose ``main`` is still empty is not blocked.
    """
    try:
        entries = await wsd.git_ls_tree_workspace(str(room_id), ref=branch)
    except Exception:
        # If we can't tell, don't block the push — the push itself will
        # surface whatever workspaced-side failure is happening.
        return True
    paths = {str(e.get("path") or "").strip() for e in entries if e.get("path")}
    return bool(paths - _EMPTY_TREE_PATHS)


async def _handle_ci_status_webhook(
    room: Room, event: str, payload: dict, db: AsyncSession
) -> dict[str, Any]:
    """internal design notes Stage 7 — apply a GitHub Actions CI verdict to the
    open ``dev → main`` promotion.

    ``event`` is ``workflow_run`` or ``check_suite``; both nest a node under
    their own key with ``status`` / ``conclusion`` / ``head_branch``. Only a
    completed run carries a verdict — anything else is acknowledged and ignored.
    """
    node = payload.get(event)
    node = node if isinstance(node, dict) else {}
    run_status = str(node.get("status") or "").lower()
    conclusion = node.get("conclusion")
    head_branch = str(node.get("head_branch") or "")

    if run_status and run_status != "completed":
        return {"ok": True, "ignored": "run not completed"}
    if not head_branch:
        return {"ok": True, "ignored": "no head_branch"}

    from app.core.room_git_flow import apply_external_ci_status

    try:
        result = await apply_external_ci_status(
            room.id, head_branch, conclusion, db, source="github"
        )
    except Exception as exc:
        logger.warning("git webhook CI status failed for room %s: %s", room.id, exc)
        return {"ok": False, "errors": [str(exc)]}
    return {"ok": True, **result}


# ── POST /rooms/{room_id}/git/webhook ────────────────────────────────────────

@router.post("/rooms/{room_id}/git/webhook")
async def git_webhook(
    room_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_session),
) -> Any:
    """
    Receive a push webhook from GitHub or GitLab.

    The endpoint is intentionally unauthenticated at the HTTP level, but the
    provider signature is mandatory and is checked before JSON parsing.

    A native ``git fetch`` pulls everything that changed — the per-file
    ``paths`` from the payload are no longer needed.
    """
    room = await _get_room_with_git(room_id, db)
    config = room.git_config or {}
    provider = config.get("provider", "github")
    secret_value = None
    access_token_value = None
    try:
        raw_body = await request.body()
        binding_id = binding_id_from_config(config, "webhook_secret_binding_id")
        if binding_id is not None:
            secret_value = await resolve_for_use(
                db=db,
                owner_id=room.creator_id,
                resource_type=SecretResourceType.ROOM,
                resource_id=room.id,
                purpose=SecretPurpose.GIT_WEBHOOK,
                binding_id=binding_id,
                request_id=request_id_from_request(request),
                source_ip=request.client.host if request.client else None,
            )
        else:
            # Migration-only fallback. New public configurations cannot write
            # this field and strict mode deliberately rejects it.
            secret_value = legacy_secret_value(config, "webhook_secret")
        if secret_value is None or not verify_git_webhook_signature(
            provider,
            raw_body,
            request.headers,
            secret_value.reveal(),
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature",
            )

        try:
            payload = json.loads(raw_body)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Invalid webhook payload") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid webhook payload")

        # internal design notes Stage 7 — a GitHub Actions status webhook
        # (``workflow_run`` / ``check_suite``) stamps ``Promotion.ci_status``
        # for the open ``dev → main`` gate. No git fetch, no token needed.
        gh_event = request.headers.get("X-GitHub-Event", "").strip().lower()
        if gh_event in ("workflow_run", "check_suite"):
            return await _handle_ci_status_webhook(room, gh_event, payload, db)

        access_binding_id = binding_id_from_config(config, "access_token_secret_binding_id")
        if access_binding_id is not None:
            access_token_value = await resolve_for_use(
                db=db,
                owner_id=room.creator_id,
                resource_type=SecretResourceType.ROOM,
                resource_id=room.id,
                purpose=SecretPurpose.GIT_HTTPS,
                binding_id=access_binding_id,
                request_id=request_id_from_request(request),
                source_ip=request.client.host if request.client else None,
            )
        else:
            access_token_value = legacy_secret_value(config, "access_token")

        token_str = access_token_value.reveal() if access_token_value else None

        # Keep user credentials in Hub memory only; do not send them to a
        # workspace container. ``workspaced`` runs git on the host
        # (git_ops.py:347), so the token never reaches a user container.
        try:
            result = await fetch_workspace_from_git(
                room_id=room_id,
                git_config=config,
                access_token=token_str,
            )
        except Exception as exc:
            logger.warning("git webhook fetch failed for room %s: %s", room_id, exc)
            return {"ok": False, "synced": 0, "errors": [str(exc)]}
        if result.get("userfiles_policy_conflict") or (
            not result.get("errors") and result.get("synced")
        ):
            await apply_userfiles_policy(
                room,
                result,
                db,
                source="remote_webhook",
            )
        if result.get("conflict") and not result.get("userfiles_policy_conflict"):
            await _record_pull_conflict(
                room_id,
                result,
                {"remote_url": config.get("repo_url"), "branch": config.get("branch", "main")},
                db,
            )
        if not result.get("errors"):
            return {"ok": True, "synced": 1, "errors": []}
        return {
            "ok": False,
            "synced": 0,
            "errors": result["errors"],
            "userfiles_policy_conflict": bool(result.get("userfiles_policy_conflict")),
            "userfiles_tracked": result.get("userfiles_tracked") or [],
        }
    except (SecretAccessDenied, SecretResourceAccessDenied, SecretUnavailable):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        ) from None
    finally:
        secret_value = None
        access_token_value = None


# ── POST /rooms/{room_id}/git/sync ───────────────────────────────────────────

class GitSyncResponse(BaseModel):
    ok: bool
    synced: int
    errors: list[str]
    skipped: int = 0
    empty_blocked: int = 0
    truncated: bool = False
    aborted: bool = False
    conflict: bool = False
    # internal design notes Stage 4 — a seed `.gitignore` add/add conflict was
    # reconciled to the remote's file instead of surfacing as a conflict.
    gitignore_autoresolved: bool = False
    # The local branch the remote was merged into.
    branch: Optional[str] = None
    # Slugs of running workspace services restarted because the pull moved the
    # checked-out commit (they would otherwise keep serving the old code).
    services_restarted: list[str] = []
    # Slugs of Browser services newly declared from the pulled
    # .legion/services.json (they wait for the user's first start).
    services_added: list[str] = []
    userfiles_policy_conflict: bool = False
    userfiles_tracked: list[str] = []
    userfiles_tracked_details: list[dict[str, Any]] = []


class GitSyncBody(BaseModel):
    # Per-branch Pull from the Git panel: fetch remote ``<branch>`` into the
    # local ``<branch>``. Omitted → the configured branch into working_branch.
    branch: Optional[str] = None


async def _export_services_manifest(room_id: UUID, db: AsyncSession) -> None:
    from app.core.workspace_lifecycle import _get_or_create_workspace
    from app.core.workspace_services import services_enabled
    from app.core.workspace_services_manifest import export_services_manifest

    if not services_enabled():
        return
    try:
        workspace = await _get_or_create_workspace(room_id, db)
        await export_services_manifest(db, room_id, workspace.id)
    except Exception:
        logger.warning("services manifest export failed for room %s", room_id, exc_info=True)


async def _record_pull_conflict(
    room_id: UUID,
    result: dict[str, Any],
    metadata: dict[str, Any],
    db: AsyncSession,
) -> None:
    branch = result.get("branch")
    remote_ref = result.get("remote_ref")
    local_sha = result.get("local_sha")
    remote_sha = result.get("remote_sha")
    if not (branch and remote_ref and local_sha and remote_sha):
        # Older workspaced versions cannot identify the two tips for review.
        await emit_event(
            room_id=room_id,
            event_type="GIT_CONFLICT",
            content="Conflict during git fetch. Resolve it manually.",
            db=db,
            metadata=metadata,
        )
        return

    new_id = uuid4()
    statement = insert(RemoteDivergence).values(
        id=new_id,
        room_id=room_id,
        branch=branch,
        remote_ref=remote_ref,
        local_sha=local_sha,
        remote_sha=remote_sha,
        conflict_files=result.get("conflict_files") or [],
    )
    incoming = statement.excluded
    tips_changed = or_(
        RemoteDivergence.remote_ref != incoming.remote_ref,
        RemoteDivergence.local_sha != incoming.local_sha,
        RemoteDivergence.remote_sha != incoming.remote_sha,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[RemoteDivergence.room_id, RemoteDivergence.branch],
        index_where=OPEN_REMOTE_DIVERGENCE,
        set_={
            "remote_ref": incoming.remote_ref,
            "local_sha": incoming.local_sha,
            "remote_sha": incoming.remote_sha,
            "conflict_files": incoming.conflict_files,
            "state": case((tips_changed, "detected"), else_=RemoteDivergence.state),
            "analysis": case((tips_changed, None), else_=RemoteDivergence.analysis),
            "decision": case((tips_changed, None), else_=RemoteDivergence.decision),
            "rework_task_id": case((tips_changed, None), else_=RemoteDivergence.rework_task_id),
        },
    ).returning(RemoteDivergence.id)
    divergence_id = (await db.execute(statement)).scalar_one()
    if divergence_id == new_id:
        # emit_event commits the new conflict and its chat message together.
        await emit_event(
            room_id=room_id,
            event_type="GIT_CONFLICT",
            content="Pull hit a conflict — review it",
            db=db,
            metadata={**metadata, "branch": branch, "remote_divergence_id": str(divergence_id)},
        )
    else:
        await db.commit()


@router.post("/rooms/{room_id}/git/sync", response_model=GitSyncResponse)
async def git_sync(
    room_id: UUID,
    request: Request,
    body: Optional[GitSyncBody] = None,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """
    Manually sync from the configured branch into the room.

    Fetch and merge on the workspace volume. A conflicting Pull opens or
    updates a review for the local branch. The first conflict in each review
    emits a ``GIT_CONFLICT`` chat event.

    An optional body ``{"branch": "dev"}`` pulls that same-named branch from
    the remote into the local one instead — for when a branch was edited on
    the remote side (the Git panel's per-branch Pull button).
    """
    await _verify_membership(room_id, current_user, db)
    room = await _get_room_with_git(room_id, db)
    pull_branch = (body.branch or "").strip() if body else ""
    branch_kwargs = (
        {"remote_branch": pull_branch, "target_branch": pull_branch} if pull_branch else {}
    )

    try:
        token_value = await _resolve_git_access_token(room, current_user, request, db)
    except (SecretAccessDenied, SecretResourceAccessDenied, SecretUnavailable):
        raise HTTPException(status_code=403, detail="Git credential is unavailable") from None
    token_str = token_value.reveal() if token_value else None
    try:
        try:
            result = await fetch_workspace_from_git(
                room_id=room_id,
                git_config=room.git_config,
                access_token=token_str,
                **branch_kwargs,
            )
        except Exception as exc:
            raise _map_workspaced_error(exc)
        conflict = bool(result.get("conflict"))
        if result.get("userfiles_policy_conflict") or (
            not result.get("errors") and result.get("synced")
        ):
            await apply_userfiles_policy(
                room,
                result,
                db,
                source="remote_pull",
            )
        if not result.get("userfiles_policy_conflict"):
            if conflict:
                await _record_pull_conflict(
                    room_id,
                    result,
                    {
                        "remote_url": room.git_config.get("repo_url"),
                        "branch": pull_branch or room.git_config.get("branch", "main"),
                    },
                    db,
                )
            elif not result.get("errors") and result.get("synced") and result.get("branch"):
                await db.execute(
                    update(RemoteDivergence)
                    .where(
                        RemoteDivergence.room_id == room_id,
                        RemoteDivergence.branch == result["branch"],
                        OPEN_REMOTE_DIVERGENCE,
                    )
                    .values(state="resolved", resolved_at=func.now())
                )
                await db.commit()
        gitignore_autoresolved = bool(result.get("gitignore_autoresolved"))
        if gitignore_autoresolved:
            try:
                await emit_event(
                    room_id=room_id,
                    event_type="GITIGNORE_RECONCILED",
                    content=(
                        "seed-`.gitignore` aligned to the remote version when merging histories"
                    ),
                    db=db,
                    metadata={
                        "remote_url": room.git_config.get("repo_url"),
                        "branch": result.get("branch"),
                    },
                )
            except Exception:
                logger.warning(
                    "git_sync: failed to emit GITIGNORE_RECONCILED for room %s",
                    room_id, exc_info=True,
                )
        services_imported: dict[str, list[str]] = {}
        services_restarted: list[str] = []
        if not result.get("errors"):
            services_imported, services_restarted = await refresh_services_after_pull(
                room_id, db, current_user, source=f"git_pull:{current_user.id}",
                head_changed=bool(result.get("head_changed")),
            )
        return GitSyncResponse(
            ok=not result.get("errors"),
            synced=result.get("synced", 0),
            errors=result.get("errors", []),
            conflict=conflict,
            gitignore_autoresolved=gitignore_autoresolved,
            branch=result.get("branch"),
            services_restarted=services_restarted,
            services_added=services_imported.get("added", []),
            userfiles_policy_conflict=bool(result.get("userfiles_policy_conflict")),
            userfiles_tracked=result.get("userfiles_tracked") or [],
            userfiles_tracked_details=result.get("userfiles_tracked_details") or [],
        )
    finally:
        token_value = None


# ── Pull conflict review ────────────────────────────────────────────────────

class GitRemoteDivergenceOut(BaseModel):
    id: UUID
    room_id: UUID
    branch: str
    remote_ref: str
    local_sha: str
    remote_sha: str
    conflict_files: list[str]
    state: str
    analysis: dict[str, Any] | None
    report: dict[str, Any] | None
    decision: str | None
    rework_task_id: UUID | None
    created_at: datetime
    resolved_at: datetime | None


class GitRemoteDivergenceReviewOut(BaseModel):
    id: UUID
    state: str


class GitRemoteDivergenceResolveBody(BaseModel):
    decision: str
    note: str | None = None
    agent_id: UUID | None = None


async def _get_remote_divergence(
    room_id: UUID, did: UUID, current_user: User, db: AsyncSession,
) -> RemoteDivergence:
    await _verify_membership(room_id, current_user, db)
    row = (await db.execute(
        select(RemoteDivergence).where(RemoteDivergence.room_id == room_id, RemoteDivergence.id == did)
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Pull conflict not found")
    return row


async def _remote_divergence_access_token(
    room_id: UUID, current_user: User, request: Request, db: AsyncSession,
) -> str | None:
    room = await _get_room_with_git(room_id, db)
    try:
        token = await _resolve_git_access_token(room, current_user, request, db)
    except (SecretAccessDenied, SecretResourceAccessDenied, SecretUnavailable):
        raise HTTPException(status_code=403, detail="Git credential is unavailable") from None
    return token.reveal() if token else None


@router.get("/rooms/{room_id}/git/remote-divergence/{did}", response_model=GitRemoteDivergenceOut)
async def get_remote_divergence(
    room_id: UUID,
    did: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> GitRemoteDivergenceOut:
    row = await _get_remote_divergence(room_id, did, current_user, db)
    report = None
    if row.analysis is not None:
        metadata = Message.event_metadata
        report = await db.scalar(
            select(metadata["report"])
            .where(
                Message.room_id == room_id, Message.event_type == "REMOTE_DIVERGENCE_REVIEW",
                metadata["remote_divergence_id"].as_string() == str(did),
                metadata["remote_ref"].as_string() == row.remote_ref,
                metadata["local_sha"].as_string() == row.local_sha,
                metadata["remote_sha"].as_string() == row.remote_sha,
            )
            .order_by(Message.timestamp.desc())
            .limit(1)
        )
    return GitRemoteDivergenceOut(**row.model_dump(), report=report or None)


async def _run_remote_divergence_review(room_id: UUID, did: UUID, access_token: str | None) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as db:
            await remote_divergence.run_remote_divergence_review(room_id, did, db, access_token=access_token)
    except DivergenceReviewError:
        logger.info("Pull conflict %s disappeared before its review completed", did)
    except Exception:
        logger.exception("Pull conflict review %s failed", did)


@router.post(
    "/rooms/{room_id}/git/remote-divergence/{did}/review",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=GitRemoteDivergenceReviewOut,
)
async def request_remote_divergence_review(
    room_id: UUID,
    did: UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> GitRemoteDivergenceReviewOut:
    row = await _get_remote_divergence(room_id, did, current_user, db)
    if row.state == "resolved":
        raise HTTPException(status_code=409, detail="The conflict is already resolved.")
    if row.state == "reviewing" or (row.state == "reviewed" and not remote_divergence.can_rereview(row)):
        return GitRemoteDivergenceReviewOut(id=did, state=row.state)

    access_token = None
    if row.state == "stale":
        access_token = await _remote_divergence_access_token(room_id, current_user, request, db)
    await db.commit()
    background_tasks.add_task(_run_remote_divergence_review, room_id, did, access_token)
    return GitRemoteDivergenceReviewOut(id=did, state="reviewing")


@router.post("/rooms/{room_id}/git/remote-divergence/{did}/resolve")
async def resolve_remote_divergence(
    room_id: UUID,
    did: UUID,
    request: Request,
    body: GitRemoteDivergenceResolveBody,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> dict[str, Any]:
    row = await _get_remote_divergence(room_id, did, current_user, db)
    if body.decision not in remote_divergence.DECISIONS:
        raise HTTPException(status_code=422, detail="Unknown Pull conflict decision.")
    if row.state not in {"reviewed", "resolved"}:
        raise HTTPException(status_code=409, detail={
            "code": "stale" if row.state == "stale" else "review_required",
            "message": "Review the conflict first.",
        })
    access_token = None
    if row.state == "reviewed":
        access_token = await _remote_divergence_access_token(room_id, current_user, request, db)
    try:
        result = await remote_divergence.resolve_remote_divergence(
            room_id, did, db, body.decision, note=body.note, agent_id=body.agent_id,
            current_user=current_user, access_token=access_token,
        )
    except DivergenceReviewError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if result.get("ok"):
        return result

    code = "resolution_failed"
    if result.get("stale"):
        code = "stale"
    elif result.get("busy"):
        code = "busy"
    raise HTTPException(status_code=409, detail={"code": code, "message": result["detail"]})


# ── POST /rooms/{room_id}/git/adopt ──────────────────────────────────────────

class GitAdoptBody(BaseModel):
    # An explicit human choice to let the transplant rewrite a local ``main``
    # that already has work on it (§3.3 divergence dialog, "accept remote as base").
    force: bool = False


class GitAdoptResponse(BaseModel):
    ok: bool
    adopted: bool = False
    diverged: bool = False
    dropped_init: bool = False
    errors: list[str] = []
    userfiles_policy_conflict: bool = False
    userfiles_tracked: list[str] = []
    userfiles_tracked_details: list[dict[str, Any]] = []


@router.post("/rooms/{room_id}/git/adopt", response_model=GitAdoptResponse)
async def git_adopt(
    room_id: UUID,
    request: Request,
    body: Optional[GitAdoptBody] = None,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """Adopt the configured external repository as this room's base
    (internal design notes §3).

    Run once, when a repo is bound for the first time (``git_config`` has no
    ``adopted_at``). It pins the room's local ``main`` to the remote's ``main``
    so the first ``dev → main`` promotion diffs only the room's own changes and
    the promotion push fast-forwards without a synthetic root commit. A
    subsequent bind of the same URL goes through the plain ``sync`` path
    instead.

    On ``diverged`` (local ``main`` already has work that is not an ancestor of
    the remote) nothing is rewritten and a ``GIT_CONFLICT`` event is emitted;
    the caller may retry with ``{"force": true}`` to transplant anyway.
    """
    await _verify_membership(room_id, current_user, db)
    room = await _get_room_with_git(room_id, db)
    force = bool(body and body.force)

    try:
        token_value = await _resolve_git_access_token(room, current_user, request, db)
    except (SecretAccessDenied, SecretResourceAccessDenied, SecretUnavailable):
        raise HTTPException(status_code=403, detail="Git credential is unavailable") from None
    token_str = token_value.reveal() if token_value else None
    try:
        try:
            result = await adopt_remote_repository(
                room_id=room_id,
                git_config=room.git_config,
                access_token=token_str,
                force=force,
            )
        except Exception as exc:
            raise _map_workspaced_error(exc)
    finally:
        token_value = None

    if result.get("userfiles_policy_conflict") or result.get("adopted"):
        await apply_userfiles_policy(
            room,
            result,
            db,
            source="remote_adopt",
        )

    if result.get("adopted"):
        await import_pulled_services(room_id, db, source=f"git_adopt:{current_user.id}")
        room.git_config = {
            **(room.git_config or {}),
            "adopted_at": datetime.now(timezone.utc).isoformat(),
        }
        flag_modified(room, "git_config")
        await db.commit()
        try:
            await emit_event(
                room_id=room_id,
                event_type="GIT_ADOPTED",
                content=(
                    "External repository accepted as the room's base — "
                    "local `main` linked to remote"
                ),
                db=db,
                metadata={
                    "remote_url": room.git_config.get("repo_url"),
                    "branch": room.git_config.get("branch", "main"),
                    "dropped_init": bool(result.get("dropped_init")),
                    "forced": force,
                },
            )
        except Exception:
            logger.warning(
                "git_adopt: failed to emit GIT_ADOPTED for room %s", room_id, exc_info=True
            )
    elif result.get("diverged"):
        try:
            await emit_event(
                room_id=room_id,
                event_type="GIT_CONFLICT",
                content=(
                    "Local `main` has diverged from remote — choose: merge the histories "
                    "(Pull from Git) or accept the external repository as the base"
                ),
                db=db,
                metadata={
                    "remote_url": room.git_config.get("repo_url"),
                    "branch": room.git_config.get("branch", "main"),
                    "adopt_diverged": True,
                },
            )
        except Exception:
            logger.warning(
                "git_adopt: failed to emit GIT_CONFLICT for room %s", room_id, exc_info=True
            )

    return GitAdoptResponse(
        ok=bool(result.get("ok")),
        adopted=bool(result.get("adopted")),
        diverged=bool(result.get("diverged")),
        dropped_init=bool(result.get("dropped_init")),
        errors=result.get("errors", []),
        userfiles_policy_conflict=bool(result.get("userfiles_policy_conflict")),
        userfiles_tracked=result.get("userfiles_tracked") or [],
        userfiles_tracked_details=result.get("userfiles_tracked_details") or [],
    )


class ReleaseTagBody(BaseModel):
    tag: str
    ref: Optional[str] = None
    message: Optional[str] = None


@router.get("/rooms/{room_id}/release-tags")
async def release_tag_suggestions(room_id: UUID, db: AsyncSession = Depends(get_session),
                                  current_user: User = Depends(deps.get_current_user)) -> Any:
    await _verify_membership(room_id, current_user, db)
    try:
        result = await wsd.git_release_tags_workspace(str(room_id))
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail={"code": "tag_failed", "message": "Could not read release tags"}) from None
    if not result.get("ok"):
        raise HTTPException(status_code=502, detail={"code": result.get("code", "tag_failed"),
                                                     "message": result.get("error", "Could not read release tags")})
    return {key: result[key] for key in ("latest", "patch", "minor")}


@router.post("/rooms/{room_id}/release-tags")
async def create_release_tag(room_id: UUID, body: ReleaseTagBody,
                             db: AsyncSession = Depends(get_session),
                             current_user: User = Depends(deps.get_current_user)) -> Any:
    await _verify_membership(room_id, current_user, db)
    from app.core import deploy_publish
    try:
        plan = await deploy_publish.check_release_tag(db, room_id, body.tag, ref=body.ref or "main")
        await deploy_publish.publish_release_tag(db, room_id, plan, message=body.message or "")
    except deploy_publish.DeployPublishError as exc:
        raise HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc)}) from None
    return {"tag": plan.tag, "sha": plan.sha}


# ── POST /rooms/{room_id}/git/push ───────────────────────────────────────────

class GitPushResponse(BaseModel):
    ok: bool
    pushed: int
    errors: list[str]
    # internal design notes §4.3 — a machine-readable hint the frontend
    # turns into "sync → promote → push" guidance instead of a force button when
    # the remote rejected the push as non-fast-forward.
    hint: Optional[str] = None


class GitPushBody(BaseModel):
    # internal design notes Stage 6: push an arbitrary local branch (e.g.
    # ``dev``) instead of the configured ``git_config["branch"]``. Omitted →
    # the configured branch, unchanged behaviour.
    branch: Optional[str] = None


@router.post("/rooms/{room_id}/git/push", response_model=GitPushResponse)
async def git_push(
    room_id: UUID,
    request: Request,
    mode: Literal["push", "force"] = "push",
    body: Optional[GitPushBody] = None,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """
    Push the room repository to a git branch.

    A single native ``git push`` on the workspace volume (one commit
    history, not 180 Contents-API calls). By default the configured
    ``git_config["branch"]`` is pushed; an optional body ``{"branch": "dev"}``
    pushes that branch instead (internal design notes Stage 6) — the local
    branch of that name is sent regardless of which branch is checked out.

    ``mode`` selects the push strategy: the default ``"push"`` is rejected
    by the remote if the branch has diverged (the response then carries
    ``hint="sync_then_promote"``); ``"force"`` applies ``--force-with-lease``
    so the user can override divergence only with an explicit, acknowledged
    choice. A branch with no real content (empty tree, or only ``.gitignore``)
    is refused with 409 — pushing it would clobber a live remote with an empty
    tree (internal design notes §4.1). The check is tied to the branch
    actually being pushed, so a ``dev`` push is not blocked by an empty ``main``.
    """
    await _verify_membership(room_id, current_user, db)
    room = await _get_room_with_git(room_id, db)
    branch = body.branch if body and body.branch else None
    push_branch = branch or (room.git_config or {}).get("branch") or "main"

    if not await _branch_has_content(room_id, push_branch):
        working = get_flow_config(room).working_branch
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Branch `{push_branch}` has no changes yet — pushing it would "
                f"overwrite the remote with an empty tree. Promote "
                f"{working} → main first, or push `{working}` if you only need a backup."
            ),
        )

    try:
        token_value = await _resolve_git_access_token(room, current_user, request, db)
    except (SecretAccessDenied, SecretResourceAccessDenied, SecretUnavailable):
        raise HTTPException(status_code=403, detail="Git credential is unavailable") from None
    token_str = token_value.reveal() if token_value else None
    # Bring .legion/services.json up to date first. It commits on the checked-out
    # working branch, so it travels with this push when that branch is pushed
    # and with the next promotion otherwise.
    await _export_services_manifest(room_id, db)
    try:
        result = await push_workspace_to_git(
            room_id=room_id,
            git_config=room.git_config,
            access_token=token_str,
            mode=mode,
            branch=branch,
        )
    finally:
        token_value = None

    errors = result.get("errors") or []
    if result.get("userfiles_push_blocked"):
        paths = result.get("userfiles_tracked") or []
        await apply_userfiles_policy(
            room,
            result,
            db,
            source="push_guard",
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "userfiles_tracked",
                "message": (
                    "Push blocked: private room files are tracked by Git. "
                    "Remove them from the index or move deliberately publishable "
                    "files into the project before retrying."
                ),
                "paths": paths,
                "action": "git rm -r --cached .userfiles",
            },
        )
    resp: dict[str, Any] = {"ok": not errors, **result}
    if errors and mode != "force" and _is_non_fast_forward(errors):
        resp["hint"] = "sync_then_promote"
    return resp


@router.get("/rooms/{room_id}/git/state", response_model=GitStateOut)
async def get_git_state(
    room_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """internal design notes Stage 2 — one-stop git state for the sidebar panel.

    Returns connection, flow config, branch tree, and open gates in a single
    request. workspaced unavailable → 200 with ``branches: []``, never 502.
    """
    await _verify_membership(room_id, current_user, db)
    # internal design notes E2 (R2) — the fallback reconciliation:
    # throttled per room, light (marks tasks only, goal completion in background).
    from app.core.branch_reconcile import reconcile_from_state

    await reconcile_from_state(room_id, db)
    return await build_git_state(room_id, db)


# ── DELETE /rooms/{room_id}/git/branch ───────────────────────────────────────

class WorkingBranchRenameBody(BaseModel):
    name: str
    # The remote already has a branch of that name and the user agreed to use it.
    confirm_remote_exists: bool = False


class WorkingBranchRenameResponse(BaseModel):
    ok: bool
    changed: bool = False
    from_branch: str
    to_branch: str
    remote_exists: bool = False
    remote_checked: bool = False
    head: Optional[str] = None
    notes: list[str] = []


@router.post(
    "/rooms/{room_id}/git/working-branch/rename",
    response_model=WorkingBranchRenameResponse,
)
async def rename_working_branch(
    room_id: UUID,
    body: WorkingBranchRenameBody,
    request: Request,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """Rename the room's working branch (internal design notes Stage 3).

    ``git branch -m`` in the room repo, then ``git_config.working_branch``.
    422 — a name that cannot be the working branch; 409 — work is moving
    through the branch (``detail.blockers``), or a branch of that name exists
    in the room. ``remote_exists=true`` with ``ok=false``: the remote already
    has that branch and nothing was changed — repeat with
    ``confirm_remote_exists`` to go ahead. The old branch on the remote stays.
    """
    from app.core import working_branch_rename as wbr

    await _verify_membership(room_id, current_user, db)
    room = await db.get(Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    token_str: Optional[str] = None
    if (room.git_config or {}).get("repo_url"):
        try:
            token_value = await _resolve_git_access_token(room, current_user, request, db)
        except (SecretAccessDenied, SecretResourceAccessDenied, SecretUnavailable):
            token_value = None  # the remote probe goes without; a public repo still answers
        token_str = token_value.reveal() if token_value else None
        token_value = None

    try:
        outcome = await wbr.rename_working_branch(
            room_id,
            body.name,
            db,
            access_token=token_str,
            confirm_remote_exists=body.confirm_remote_exists,
            user_id=current_user.id,
        )
    except wbr.RenameRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail()) from None
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        raise _map_workspaced_error(exc) from None
    finally:
        token_str = None

    return WorkingBranchRenameResponse(
        ok=outcome.ok,
        changed=outcome.changed,
        from_branch=outcome.from_branch,
        to_branch=outcome.to_branch,
        remote_exists=outcome.remote_exists,
        remote_checked=outcome.remote_checked,
        head=outcome.head,
        notes=outcome.notes,
    )


class GitDeleteBranchResponse(BaseModel):
    ok: bool
    deleted: bool = False
    backup_ref: Optional[str] = None
    detail: Optional[str] = None
    # E1 (R1): task branches that went with a deleted goal branch.
    cascade_deleted: list[str] = []


@router.delete("/rooms/{room_id}/git/branch", response_model=GitDeleteBranchResponse)
async def delete_git_branch(
    room_id: UUID,
    name: str,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """Discard a branch from the Git panel — the user's own "this branch is not needed".

    The counterpart of the ``delete_branch`` divergence resolution, but
    available on any branch without waiting for a divergence: a goal branch
    whose goal was never really finished, a task branch closed by hand, a
    stray ``other`` branch. Same recoverable mechanics — ``workspaced`` tags
    the tip under ``refs/legion/trash/`` before ``git branch -D``, so the
    commits stay reachable.

    Refused for the release/working branch, for a branch a live session is
    committing onto, and for a task branch whose agent is running right now
    (``can_delete`` on the branch node mirrors these rules). The linked task
    is cancelled and an open goal gate is closed, so the tree and the gate
    queue do not keep pointing at a branch that no longer exists. Deleting a
    local branch never touches the remote.
    """
    await _verify_membership(room_id, current_user, db)
    room = await db.get(Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    cfg = get_flow_config(room)
    branch = (name or "").strip()
    if not branch:
        raise HTTPException(status_code=422, detail="branch name is required")
    if branch in (cfg.release_branch, cfg.working_branch):
        raise HTTPException(
            status_code=409,
            detail=f"Branch '{branch}' cannot be deleted — it is the thread's main branch.",
        )

    # Live session working on this branch → refuse (its commits would vanish
    # mid-flight and the container would keep writing to a dead ref).
    live_sessions: list[SessionRow] = (await db.execute(
        select(SessionRow).where(
            SessionRow.room_id == room_id,
            SessionRow.closed_at.is_(None),
        )
    )).scalars().all()
    if any(session_branch_name(s.id) == branch for s in live_sessions):
        raise HTTPException(
            status_code=409,
            detail="A live session is running on the branch — close it, then delete.",
        )

    task: Optional[Task] = (await db.execute(
        select(Task).where(Task.room_id == room_id, Task.branch_name == branch)
    )).scalars().first()
    if task is not None and _task_state_enum(task) in _RUNNING_TASK_STATES:
        raise HTTPException(
            status_code=409,
            detail="A task is running — stop it, then delete the branch.",
        )

    if branch.startswith(PIPELINE_BRANCH_PREFIX):
        from app.models.pipeline import RUN_TERMINAL_STATUSES, PipelineRun

        run = (await db.execute(
            select(PipelineRun).where(
                PipelineRun.room_id == room_id, PipelineRun.run_branch == branch,
            )
        )).scalars().first()
        if run is not None and run.status not in RUN_TERMINAL_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"The pipeline run of this branch is {run.status} — finish or cancel it, then delete.",
            )

    if task is not None and getattr(task, "worktree", None):
        # git refuses to delete a branch another worktree holds: release the
        # task's own tree first (its pending files are parked on the branch,
        # which the backup tag below keeps).
        from app.core.task_trees import remove_task_tree

        await remove_task_tree(room_id, task, db)

    goal: Optional[RoomGoal] = (await db.execute(
        select(RoomGoal).where(RoomGoal.room_id == room_id, RoomGoal.branch_name == branch)
    )).scalars().first()

    # internal design notes E1 (R1) — a goal branch takes along
    # the branches of its tasks whose work is already in it (workspaced checks
    # ancestry under the same lock); the rest stay and fall back to working_branch.
    # The helper is shared with the goal divergence ``delete_branch`` (E3).
    cascade_deleted: list[str] = []
    cascade_backups: dict[str, str] = {}
    try:
        if goal is not None:
            from app.core.goal_divergence import discard_goal_branch

            res = await discard_goal_branch(
                room_id, goal, db, working_branch=cfg.working_branch,
                live_branches={session_branch_name(s.id) for s in live_sessions},
            )
            cascade_deleted = list(res.get("cascade_deleted") or [])
            cascade_backups = dict(res.get("cascade_backups") or {})
        else:
            res = await wsd.git_discard_branch_workspace(
                str(room_id), branch, working_branch=cfg.working_branch
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete_git_branch: workspaced failed for %s: %s", branch, exc)
        raise HTTPException(status_code=502, detail=f"workspaced unavailable: {exc}") from None

    if res.get("busy"):
        raise HTTPException(status_code=409, detail="The working tree is busy — try again.")
    if not res.get("ok"):
        raise HTTPException(
            status_code=409,
            detail=res.get("stderr") or "Could not delete the branch.",
        )

    backup_ref = res.get("backup_ref")
    deleted = bool(res.get("deleted"))

    # ── Detach the entities that pointed at the branch ────────────────────
    if task is not None:
        if _task_state_enum(task) not in _TERMINAL_TASK_STATES:
            task.state = TaskState.CANCELLED
        task.divergence_state = "resolved"
        db.add(task)

    # The goal branch's cascade tasks, the gate and goal.branch_name were
    # detached by discard_goal_branch; a goal review still open is closed here.
    if goal is not None and getattr(goal, "divergence_state", None) in ("detected", "reviewing", "reviewed"):
        goal.divergence_state = "resolved"
        db.add(goal)

    await db.flush()

    await emit_event(
        room_id=room_id,
        event_type="BRANCH_DELETED",
        content=(
            f"Branch '{branch}' deleted by the user"
            + (f" (backup: {backup_ref})" if backup_ref else "")
            + ("; task cancelled" if task is not None else "")
            + (
                f"; with its merged task branches: {', '.join(cascade_deleted)}"
                if cascade_deleted else ""
            )
            + ("; goal gate closed" if goal is not None and goal.review_state == "rejected" else "")
            + "."
        ),
        db=db,
        task_id=task.id if task is not None else None,
        metadata={
            "branch": branch,
            "backup_ref": backup_ref,
            "deleted_by": str(current_user.id),
            "task_id": str(task.id) if task is not None else None,
            "goal_id": str(goal.id) if goal is not None else None,
            "cascade_deleted": cascade_deleted,
            "cascade_backup_refs": cascade_backups,
        },
    )
    await db.commit()

    # internal design notes E2 — the deletion may close other
    # divergences (a branch gone, a base moved).
    from app.core.branch_reconcile import reconcile_after_git_change

    await reconcile_after_git_change(room_id, db)

    return GitDeleteBranchResponse(
        ok=True,
        deleted=deleted,
        backup_ref=backup_ref,
        detail=None if deleted else res.get("stderr"),
        cascade_deleted=cascade_deleted,
    )


# ── POST /rooms/{room_id}/git/cleanup ────────────────────────────────────────

class GitCleanupBody(BaseModel):
    dry_run: bool = True
    # Apply only these candidates; omitted → every candidate of the dry run.
    names: Optional[list[str]] = None


class GitCleanupBranchOut(BaseModel):
    name: str
    kind: str
    base: Optional[str] = None
    merged_into: Optional[str] = None
    title: str = ""
    entity_type: Optional[str] = None
    entity_id: Optional[str] = None
    reason: Optional[str] = None


class GitCleanupKeptOut(BaseModel):
    name: str
    reason: str = ""


class GitCleanupResponse(BaseModel):
    ok: bool
    dry_run: bool
    working_branch: Optional[str] = None
    candidates: list[GitCleanupBranchOut] = []
    skipped: list[GitCleanupBranchOut] = []
    deleted: list[str] = []
    kept: list[GitCleanupKeptOut] = []
    backup_refs: dict[str, str] = {}
    error: Optional[str] = None


@router.post("/rooms/{room_id}/git/cleanup", response_model=GitCleanupResponse)
async def git_cleanup_merged(
    room_id: UUID,
    body: GitCleanupBody,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """internal design notes E4 — "Clean up merged".

    ``dry_run`` (default) lists the local branches whose work is already in
    their base or in the working branch: ``candidates`` may go, ``skipped``
    stay (live session, unfinished task, active goal, running pipeline, task
    tree, open review — ``reason`` says which). Applying deletes the
    candidates (or ``names`` of them), each checked again under the room's git
    lock and tag-backed under ``refs/legion/trash/``; the remote is never
    touched. 409 — the working tree is busy.
    """
    from app.core import branch_cleanup

    await _verify_membership(room_id, current_user, db)
    room = await db.get(Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    if body.dry_run:
        plan = await branch_cleanup.plan_cleanup(room_id, db)
        return GitCleanupResponse(dry_run=True, **plan)
    try:
        res = await branch_cleanup.apply_cleanup(
            room_id, db, names=body.names, actor_user_id=current_user.id, via="panel",
        )
    except branch_cleanup.BranchActionError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    return GitCleanupResponse(
        ok=res.get("ok", False),
        dry_run=False,
        working_branch=res.get("working_branch"),
        candidates=[],
        skipped=res.get("skipped") or [],
        deleted=res.get("deleted") or [],
        kept=res.get("kept") or [],
        backup_refs=res.get("backup_refs") or {},
        error=res.get("error"),
    )


# ── POST /rooms/{room_id}/git/repair ─────────────────────────────────────────

class GitRepairFixOut(BaseModel):
    what: str
    subject: str
    id: Optional[str] = None
    title: str = ""
    name: Optional[str] = None
    detail: str = ""
    rebased: list[str] = []


class GitRepairReviewOut(BaseModel):
    name: str
    kind: str
    base: Optional[str] = None
    title: str = ""
    entity_type: Optional[str] = None
    entity_id: Optional[str] = None
    divergence_kind: Optional[str] = None
    reason: str = ""


class GitRepairCleanupOut(BaseModel):
    candidates: list[GitCleanupBranchOut] = []
    skipped: list[GitCleanupBranchOut] = []


class GitRepairBody(BaseModel):
    # E8: the report only — nothing written, no chat card.
    dry_run: bool = False


class GitRepairResponse(BaseModel):
    ok: bool
    dry_run: bool = False
    working_branch: Optional[str] = None
    fixed: list[GitRepairFixOut] = []
    cleanup: GitRepairCleanupOut = GitRepairCleanupOut()
    needs_review: list[GitRepairReviewOut] = []
    warnings: list[str] = []
    summary: str = ""
    error: Optional[str] = None


@router.post("/rooms/{room_id}/git/repair", response_model=GitRepairResponse)
async def git_repair_branches(
    room_id: UUID,
    body: Optional[GitRepairBody] = None,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(deps.get_current_user),
) -> Any:
    """internal design notes E7 — "Repair branches".

    For a room tangled before the branch hygiene fixes: clears goal branch
    records that point at deleted branches (E1), reconciles every open
    divergence with git (E2), and runs the cleanup dry run (E4). Nothing is
    deleted from git. The result is posted as one ``BRANCHES_REPAIRED`` card
    in the chat: what was fixed, which merged branches may be deleted, which
    branches need a review. ``ok=false`` — workspaced unreachable, nothing changed.
    ``{"dry_run": true}`` — the same report, nothing written, no card (E8).
    """
    from app.core.branch_repair import repair_branches

    await _verify_membership(room_id, current_user, db)
    room = await db.get(Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    res = await repair_branches(
        room_id, db, actor_user_id=current_user.id, via="panel",
        dry_run=bool(body and body.dry_run),
    )
    return GitRepairResponse(**res)
