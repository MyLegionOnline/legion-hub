"""Rebuild the tangled room of 2026-12-10 on the dev stand (dev only).

internal design notes E8. The room where the problem was
found lives on another device; this script recreates its shape in a fresh room
so "Repair branches", the cleanup, the divergence review and the checks on
the merge result can be accepted on a real repository and real DB rows.

Every piece below maps to a point of the plan's "Problem" section. The room
gets a small C project (the workspace image has gcc, not Go) and a ``build``
check in ``.legion/run.json``; ``get_gitlab_token`` stands in for the
duplicated ``GetGitLabToken``.

1. Goal "GitLab token" (completed): its two task branches were merged into the
   goal branch, the goal branch into dev, then the goal branch was deleted —
   ``goal.branch_name`` still names it. Task branches float without a base.
2. Task "Save the GitLab token in the README": ``divergence_state=reviewed``,
   waiting for review, but its branch was merged into dev by hand.
3. Task "Rename the config file": ``divergence_state=reviewing`` with no review
   running (stuck), and a real conflict with dev.
4. Goal "Deploy settings" (completed, branch not in dev): conflicts with dev on
   ``load_config``. Before the fixes this only posted GIT_CONFLICT; merging it
   from the panel now opens the goal's divergence review.
5. Self-made task "Resolve merge conflict: goal/… → dev" with the goal's
   ``goal_id`` (based on the goal branch, so it can never settle the conflict),
   failed, its branch left behind.
6. Task "Locally merge the hanging goal branches into dev": completed, its
   branch was cut from an old dev and dev moved on (▲/▼ both ways).
7. Task "Read the GitLab token from the secret store": waiting for review, its
   branch adds a second ``get_gitlab_token`` elsewhere in the file. It merges
   with dev without a text conflict and the result does not compile — the
   merge must stop on the checks (E6) and dev must keep building.
8. Goal "Docs" (completed): goal branch alive and merged into dev, two task
   branches merged into it — for "delete the goal branch with its tasks" (E1).

Run inside the backend container::

    python -m scripts.seed_branch_hygiene_case --user someone@example.com
    python -m scripts.seed_branch_hygiene_case            # the hub owner

Prints the room id and what to check. Creates a new room every run; delete
the room in the UI when done.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import sys
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from app.db.session import engine

WORKING = "dev"

BASE_C = """#include <stdio.h>
#include <stdlib.h>

const char *config_path(void) { return "config.ini"; }

/* -- tokens -- */

int load_config(void) {
    return 0;
}

/* -- helpers -- */

int config_version(void) { return 1; }

/* -- end -- */
"""

RUN_JSON = json.dumps({
    "checks": [{
        "name": "build",
        "command": "gcc -Wall -Werror -c src/config.c -o /tmp/legion-check-config.o",
        "quick": True,
    }],
}, indent=2) + "\n"

# What the git part needs to know about the rows: branch names.
IDS = (
    "g1", "t1", "t2",  # 1
    "t3",              # 2
    "t4",              # 3
    "g2", "t6",        # 4
    "t5",              # 5 (self-made conflict task)
    "t7",              # 6
    "t8",              # 7
    "g3", "t9", "t10",  # 8
)


def branch_names(ids: dict[str, UUID]) -> dict[str, str]:
    from app.core.room_git_flow import goal_branch_name, task_branch_name

    titles = {"g1": "GitLab token", "g2": "Deploy settings", "g3": "Docs"}
    out: dict[str, str] = {}
    for key, value in ids.items():
        out[key] = goal_branch_name(value, titles[key]) if key.startswith("g") else task_branch_name(value)
    return out


def git_script(b: dict[str, str]) -> str:
    """The repository history, oldest first. ``b`` — branch name per key."""
    q = {k: shlex.quote(v) for k, v in b.items()}
    return f"""set -euo pipefail
cd /workspace
commit() {{ git add -A && git commit -q -m "$1"; }}
merge() {{ git merge -q --no-ff --no-edit "$1"; }}
insert_after() {{  # insert_after <marker> <line> <file>
  python3 - "$1" "$2" "$3" <<'PY'
import sys
marker, line, path = sys.argv[1:]
text = open(path).read()
assert marker in text, marker
open(path, "w").write(text.replace(marker, marker + "\\n" + line, 1))
PY
}}
replace() {{  # replace <old> <new> <file>
  python3 - "$1" "$2" "$3" <<'PY'
import sys
old, new, path = sys.argv[1:]
text = open(path).read()
assert old in text, old
open(path, "w").write(text.replace(old, new, 1))
PY
}}

git checkout -q {WORKING}
mkdir -p src docs .legion
cat > src/config.c <<'C'
{BASE_C}C
cat > .legion/run.json <<'J'
{RUN_JSON}J
printf '# Config service\\n\\nSmall C config library.\\n' > README.md
printf '# Docs\\n' > docs/index.md
commit "base: config library"

# 7. second get_gitlab_token, cut before the first one exists
git checkout -q -b {q['t8']} {WORKING}
insert_after '/* -- helpers -- */' 'static const char *secret_store_get(const char *key) {{ (void)key; return NULL; }}
const char *get_gitlab_token(void) {{ return secret_store_get("gitlab"); }}' src/config.c
commit "Read the GitLab token from the secret store"

# 3. rename the config file (will conflict with dev)
git checkout -q -b {q['t4']} {WORKING}
replace '"config.ini"' '"settings.ini"' src/config.c
commit "Rename the config file to settings.ini"

# 6. the "merge everything" task, cut from the old dev
git checkout -q -b {q['t7']} {WORKING}
printf 'Merged goal branches by hand.\\n' > docs/merge-notes.md
commit "Notes on merging the hanging goal branches"

# 1. goal GitLab token: two tasks → goal → dev, then the goal branch is deleted
git checkout -q -b {q['g1']} {WORKING}
git checkout -q -b {q['t1']} {q['g1']}
insert_after '/* -- tokens -- */' 'const char *get_gitlab_token(void) {{ return getenv("GITLAB_TOKEN"); }}' src/config.c
commit "Load the GitLab token from the environment"
git checkout -q {q['g1']} && merge {q['t1']}
git checkout -q -b {q['t2']} {q['g1']}
printf '\\nGITLAB_TOKEN is read from the environment.\\n' >> README.md
commit "Document GITLAB_TOKEN"
git checkout -q {q['g1']} && merge {q['t2']}
git checkout -q {WORKING} && merge {q['g1']}
git branch -q -D {q['g1']}

# 2. merged into dev by hand while its divergence review was open
git checkout -q -b {q['t3']} {WORKING}
printf 'Tokens: see docs/tokens.md.\\n' > docs/tokens.md
commit "Save the GitLab token in the README"
git checkout -q {WORKING} && merge {q['t3']}

# dev moves: the config file gets another name (conflicts with 3)
replace '"config.ini"' '"app.ini"' src/config.c
commit "Use app.ini"

# 4. goal Deploy settings: conflicts with dev on load_config
git checkout -q -b {q['g2']} {WORKING}
git checkout -q -b {q['t6']} {q['g2']}
replace 'return 0;' 'return 1; /* deploy settings loaded */' src/config.c
commit "Load deploy settings"
git checkout -q {q['g2']} && merge {q['t6']}
git checkout -q {WORKING}
replace 'return 0;' 'return -1; /* not configured */' src/config.c
commit "load_config reports a missing config"

# 5. self-made "resolve the conflict" task based on the goal branch
git checkout -q -b {q['t5']} {q['g2']}
replace 'return 1; /* deploy settings loaded */' 'return 1; /* resolved? */' src/config.c
commit "Resolve merge conflict with dev"

# 8. goal Docs: alive, merged into dev, its tasks merged into it
git checkout -q -b {q['g3']} {WORKING}
git checkout -q -b {q['t9']} {q['g3']}
printf 'Install: make\\n' > docs/install.md
commit "Install notes"
git checkout -q {q['g3']} && merge {q['t9']}
git checkout -q -b {q['t10']} {q['g3']}
printf 'Usage: link libconfig\\n' > docs/usage.md
commit "Usage notes"
git checkout -q {q['g3']} && merge {q['t10']}
git checkout -q {WORKING} && merge {q['g3']}

git checkout -q {WORKING}
git branch --format='%(refname:short)'
"""


async def _pick_user(db: AsyncSession, email: str | None):
    from app.models.user import User

    stmt = select(User).where(User.email == email) if email else (
        select(User).where(User.is_owner.is_(True)).limit(1)
    )
    user = (await db.execute(stmt)).scalars().first()
    if user is None:
        raise SystemExit(f"user not found: {email or '(hub owner)'}")
    return user


async def _pick_agent(db: AsyncSession, user_id: UUID):
    from app.models.agent import Agent

    return (await db.execute(
        select(Agent).where(Agent.owner_id == user_id, Agent.system_role.is_(None)).limit(1)
    )).scalars().first()


async def _wait_running(room_id: UUID, timeout: float = 120.0) -> None:
    from app.core import workspaced_client as wsd

    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        status = await wsd.get_workspace_status(str(room_id))
        if (status or {}).get("status") == "running":
            return
        if asyncio.get_event_loop().time() > deadline:
            raise SystemExit(f"workspace did not start: {status}")
        await asyncio.sleep(2)


def _rows(room_id: UUID, ids: dict[str, UUID], b: dict[str, str], agent_id) -> list[Any]:
    from app.models.goal import GoalStatus, RoomGoal
    from app.models.task import Task, TaskState

    now = datetime.utcnow()

    def goal(key, title, status, branch=True, **kw):
        return RoomGoal(
            id=ids[key], room_id=room_id, title=title, status=status,
            branch_name=b[key] if branch else None,
            completed_at=now if status == GoalStatus.COMPLETED else None, **kw,
        )

    def task(key, title, state, goal_key=None, **kw):
        return Task(
            id=ids[key], room_id=room_id, title=title, state=state,
            goal_id=ids[goal_key] if goal_key else None, branch_name=b[key],
            assigned_agent_id=agent_id, **kw,
        )

    g2 = b["g2"]
    return [
        # 1
        goal("g1", "GitLab token", GoalStatus.COMPLETED, review_state="approved"),
        task("t1", "Load the GitLab token from the environment", TaskState.COMPLETED, "g1"),
        task("t2", "Document GITLAB_TOKEN", TaskState.COMPLETED, "g1"),
        # 2
        task("t3", "Save the GitLab token in the README", TaskState.WAITING_REVIEW,
             divergence_state="reviewed", divergence_kind="conflict"),
        # 3
        task("t4", "Rename the config file", TaskState.WAITING_REVIEW,
             divergence_state="reviewing", divergence_kind="conflict"),
        # 4
        goal("g2", "Deploy settings", GoalStatus.COMPLETED),
        task("t6", "Load deploy settings", TaskState.COMPLETED, "g2"),
        # 5
        task("t5", f"Resolve merge conflict: {g2} → dev", TaskState.FAILED, "g2"),
        # 6
        task("t7", "Locally merge the hanging goal branches into dev", TaskState.COMPLETED),
        # 7
        task("t8", "Read the GitLab token from the secret store", TaskState.WAITING_REVIEW,
             ci_status="passed", risk="normal"),
        # 8
        goal("g3", "Docs", GoalStatus.COMPLETED, review_state="approved"),
        task("t9", "Install notes", TaskState.COMPLETED, "g3"),
        task("t10", "Usage notes", TaskState.COMPLETED, "g3"),
    ]


async def main(email: str | None, name: str | None) -> int:
    from app.core import workspaced_client as wsd
    from app.core.workspace_lifecycle import ensure_workspace_started
    from app.models.room import Room, RoomAgentLink, RoomUserLink

    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as db:
        user = await _pick_user(db, email)
        agent = await _pick_agent(db, user.id)
        room = Room(
            name=name or f"Branch hygiene case {datetime.utcnow():%m-%d %H:%M}",
            creator_id=user.id,
            git_config={"working_branch": WORKING, "ci_provider": "workspace"},
        )
        db.add(room)
        await db.flush()
        db.add(RoomUserLink(room_id=room.id, user_id=user.id))
        if agent is not None:
            from app.models.agent_memory import AgentMemory

            db.add(RoomAgentLink(room_id=room.id, agent_id=agent.id))
            db.add(AgentMemory(room_id=room.id, agent_id=agent.id))
        await db.commit()
        print(f"room {room.id} '{room.name}' for {user.email}"
              + (f", agent {agent.nickname}" if agent is not None else ", no agent (rework needs one)"))

        await ensure_workspace_started(room.id, db, quota_owner_id=user.id, background=False)
        await _wait_running(room.id)
        await wsd.ensure_base_branches(str(room.id), WORKING)

        ids = {k: uuid4() for k in IDS}
        b = branch_names(ids)
        env = {
            "GIT_AUTHOR_NAME": "Legion seed", "GIT_AUTHOR_EMAIL": "seed@legion.invalid",
            "GIT_COMMITTER_NAME": "Legion seed", "GIT_COMMITTER_EMAIL": "seed@legion.invalid",
        }
        res = await wsd.exec_in_workspace(
            str(room.id), ["bash", "-c", git_script(b)], timeout_sec=120, env=env,
        )
        if res.get("exit_code") != 0:
            print("git history failed:", res.get("stdout", ""), res.get("stderr", ""), sep="\n")
            return 1

        for row in _rows(room.id, ids, b, agent.id if agent is not None else None):
            db.add(row)
        await db.commit()

    print("branches:", ", ".join(sorted(b.values())))
    print("""
Check (internal design notes E8):
 - Repair branches, report only: POST /rooms/<id>/git/repair {"dry_run": true}
 - Repair branches (panel 🔧): the GitLab token goal record is cleared, its task
   branches sit under dev as merged; the README task closes as merged; the stuck
   rename review is back to detected; the cleanup lists the merged branches.
 - Merge "Read the GitLab token from the secret store": stops on the build check,
   dev does not move, the divergence review shows the compiler error.
 - Merge the "Deploy settings" goal: conflict → goal divergence review → rework.
 - Delete the "Docs" goal branch: its two task branches go with it (backup tags).
 - dev builds: gcc -Wall -Werror -c src/config.c
""")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--user", help="owner e-mail (default: the hub owner)")
    parser.add_argument("--name", help="room name")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.user, args.name)))
