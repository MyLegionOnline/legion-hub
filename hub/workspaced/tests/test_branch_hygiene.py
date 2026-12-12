"""internal design notes E0 — the 2026-12-10 room, reproduced in git.

What the room looked like: a goal with two tasks, both task branches merged
into the goal branch, the goal branch merged into dev and then deleted. The
task branches were already in dev, yet the panel showed them as unmerged roots
without ahead/behind, because their recorded base no longer existed. Later an
agent in a task merged branches straight into dev, and a merge with no textual
conflict left two copies of one Go function in dev.

Tests marked ``xfail(strict=True)`` are the red ones: each names the stage that
turns it green, and must lose its marker in that stage (strict: an unexpected
pass fails the run). Unmarked tests pin git facts the fixes rely on.

The workspaced API that E5 and E6 add is not designed yet; these tests call it
by the names the plan proposes (``git_discard_branches``, ``git_merge_preview``,
``git_snapshot_guarded_refs`` / ``git_restore_guarded_refs``). Rename here if
the stage settles on other names.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app import git_ops

_CFG = ["-c", "core.autocrlf=false"]


def _g(root: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(
        ["git", *_CFG, "-C", str(root), *args],
        capture_output=True, text=True, check=check,
    )
    return r.stdout.strip()


def _commit(root: Path, path: str, text: str, message: str) -> None:
    (root / path).write_text(text)
    _g(root, "add", "-A")
    _g(root, "commit", "-m", message)


@pytest.fixture
def room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(git_ops, "WORKSPACE_DATA_DIR", tmp_path)
    # chown is a no-op outside the real volume (and needs root) — skip it.
    monkeypatch.setattr(git_ops, "chown_workspace_tree", lambda *_a, **_kw: None)
    room_id = "branch-hygiene-room"
    git_ops.git_init(room_id)
    root = tmp_path / room_id
    _g(root, "config", "user.name", "Test")
    _g(root, "config", "user.email", "test@example.com")
    _commit(root, "dev.txt", "dev seed\n", "dev: seed")
    return room_id, root


GOAL = "goal/g1-gitlab-token"
TASKS = ("task/aaaa1111", "task/bbbb2222")


def _goal_with_two_merged_tasks(room_id: str, root: Path, *, delete_goal: bool) -> None:
    """goal ← task/a, task/b (both merged); goal → dev; optionally goal deleted."""
    _g(root, "checkout", "-b", GOAL, "dev")
    for i, task in enumerate(TASKS):
        _g(root, "checkout", "-b", task, GOAL)
        _commit(root, f"t{i}.txt", f"task {i}\n", f"{task} work")
        _g(root, "checkout", GOAL)
        _g(root, "merge", "--no-ff", task, "-m", f"merge {task}")
    _g(root, "checkout", "dev")
    _g(root, "merge", "--no-ff", GOAL, "-m", f"merge goal: {GOAL} → dev")
    if delete_goal:
        res = git_ops.git_discard_branch(room_id, GOAL, "dev")
        assert res["ok"] and res["deleted"], res


# ── Item 1: task branches lose their base when the goal branch is deleted ────

def test_task_branches_of_deleted_goal_are_in_dev(room):
    """The fact the panel must show: git says these branches are merged into dev."""
    room_id, root = room
    _goal_with_two_merged_tasks(room_id, root, delete_goal=True)

    by_name = {b["name"]: b for b in git_ops.git_list_branches(room_id, {t: "dev" for t in TASKS})}

    for task in TASKS:
        assert by_name[task]["merged"] is True
        assert by_name[task]["ahead"] == 0


def test_missing_base_is_reported_not_silent(room):
    """Today the backend still sends the deleted goal branch as the base: rev-list
    fails and the branch comes back with merged/ahead/behind = None, which the
    panel reads as "not merged" and shows as a root without arrows."""
    room_id, root = room
    _goal_with_two_merged_tasks(room_id, root, delete_goal=True)

    by_name = {b["name"]: b for b in git_ops.git_list_branches(room_id, {t: GOAL for t in TASKS})}

    for task in TASKS:
        assert by_name[task]["merged"] is None
        assert by_name[task].get("base_missing") is True


def test_goal_delete_cascades_to_merged_task_branches(room):
    room_id, root = room
    _goal_with_two_merged_tasks(room_id, root, delete_goal=False)
    # A third task branch with work the goal never got — must survive.
    _g(root, "checkout", "-b", "task/cccc3333", GOAL)
    _commit(root, "t3.txt", "unmerged work\n", "task c work")
    _g(root, "checkout", "dev")

    res = git_ops.git_discard_branches(
        room_id, [GOAL, *TASKS, "task/cccc3333"], only_if_ancestor_of=GOAL, working_branch="dev",
    )

    assert res["ok"] is True
    heads = _g(root, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
    assert GOAL not in heads
    for task in TASKS:
        assert task not in heads
    assert "task/cccc3333" in heads
    trash = _g(root, "for-each-ref", "--format=%(refname)", "refs/legion/trash/")
    for name in (GOAL, *TASKS):
        assert name.replace("/", "-") in trash or name in trash


# ── Item 4: an agent in a task moves the working branch ──────────────────────

def _task_with_foreign_branch(root: Path) -> None:
    _g(root, "checkout", "-b", "task/other", "dev")
    _commit(root, "other.txt", "other\n", "other task work")
    _g(root, "checkout", "-b", "task/mine", "dev")
    _commit(root, "mine.txt", "mine\n", "my task work")


def test_agent_merge_into_dev_is_rolled_back(room):
    room_id, root = room
    _task_with_foreign_branch(root)
    dev_before = _g(root, "rev-parse", "dev")

    snap = git_ops.git_snapshot_guarded_refs(room_id, task_branch="task/mine", working_branch="dev")
    # The agent's bash: "merge all the hanging branches into dev".
    _g(root, "checkout", "dev")
    _g(root, "merge", "--no-ff", "task/other", "-m", "agent: merge task/other")
    moved_sha = _g(root, "rev-parse", "dev")
    res = git_ops.git_restore_guarded_refs(room_id, snap, task_branch="task/mine")

    assert res["moved"] == ["dev"]
    assert _g(root, "rev-parse", "dev") == dev_before
    assert git_ops.git_current_branch(room_id) == "task/mine"
    backups = _g(root, "for-each-ref", "--format=%(objectname)", "refs/legion/trash/").splitlines()
    assert moved_sha in backups


def test_agent_merge_into_own_task_branch_is_kept(room):
    room_id, root = room
    _task_with_foreign_branch(root)
    snap = git_ops.git_snapshot_guarded_refs(room_id, task_branch="task/mine", working_branch="dev")
    _g(root, "merge", "--no-ff", "task/other", "-m", "agent: bring task/other into my branch")
    mine = _g(root, "rev-parse", "task/mine")

    res = git_ops.git_restore_guarded_refs(room_id, snap, task_branch="task/mine")

    assert res["moved"] == []
    assert _g(root, "rev-parse", "task/mine") == mine


def test_legion_merge_during_the_command_is_kept(room):
    """Legion's own merge into dev while the agent's command runs is not rolled back;
    an agent move after it returns dev to Legion's tip, not the snapshot's."""
    room_id, root = room
    _task_with_foreign_branch(root)
    snap = git_ops.git_snapshot_guarded_refs(room_id, task_branch="task/mine", working_branch="dev")

    res = git_ops.git_merge_branch(room_id, "task/other", target="dev", strategy=None)
    assert res["ok"] is True, res
    legion_dev = _g(root, "rev-parse", "dev")
    _g(root, "checkout", "task/mine")

    assert git_ops.git_restore_guarded_refs(room_id, snap, task_branch="task/mine")["moved"] == []
    assert _g(root, "rev-parse", "dev") == legion_dev

    snap = git_ops.git_snapshot_guarded_refs(room_id, task_branch="task/mine", working_branch="dev")
    git_ops.git_merge_branch(room_id, "task/mine", target="dev", strategy=None)
    legion_dev = _g(root, "rev-parse", "dev")
    _g(root, "checkout", "dev")
    _commit(root, "agent.txt", "agent\n", "agent commits on dev")
    res = git_ops.git_restore_guarded_refs(room_id, snap, task_branch="task/mine")

    assert res["moved"] == ["dev"]
    assert _g(root, "rev-parse", "dev") == legion_dev


def test_deleted_foreign_branch_is_restored(room):
    room_id, root = room
    _task_with_foreign_branch(root)
    other = _g(root, "rev-parse", "task/other")
    snap = git_ops.git_snapshot_guarded_refs(room_id, task_branch="task/mine", working_branch="dev")
    _g(root, "branch", "-D", "task/other")
    _g(root, "checkout", "-b", "goal/agent-made", "dev")  # creating is not moving

    res = git_ops.git_restore_guarded_refs(room_id, snap, task_branch="task/mine")

    assert res["moved"] == ["task/other"]
    assert _g(root, "rev-parse", "task/other") == other
    assert git_ops.git_current_branch(room_id) == "task/mine"
    assert _g(root, "rev-parse", "--verify", "goal/agent-made")


def test_uncommitted_work_blocking_the_way_back_is_backed_up(room):
    room_id, root = room
    _task_with_foreign_branch(root)
    snap = git_ops.git_snapshot_guarded_refs(room_id, task_branch="task/mine", working_branch="dev")
    _g(root, "checkout", "dev")
    _commit(root, "mine.txt", "dev's own mine.txt\n", "agent: commit on dev")
    (root / "mine.txt").write_text("half-done edit\n")

    res = git_ops.git_restore_guarded_refs(room_id, snap, task_branch="task/mine")

    assert res["moved"] == ["dev"] and res["head_restored"] is True
    assert git_ops.git_current_branch(room_id) == "task/mine"
    assert res["head_backup"], res
    assert _g(root, "show", f"{res['head_backup']}:mine.txt") == "half-done edit"


def test_file_commit_on_protected_working_branch_is_refused(room):
    room_id, root = room
    _g(root, "checkout", "-b", "task/mine", "dev")
    _g(root, "checkout", "dev")
    (root / "x.txt").write_text("x\n")

    with pytest.raises(git_ops.BranchProtectedError):
        git_ops.git_commit(room_id, "agent write", protected_branches=["dev"])
    _g(root, "checkout", "task/mine")
    assert git_ops.git_commit(room_id, "agent write", protected_branches=["dev"])


# ── Item 5: a clean merge that breaks the build ──────────────────────────────

_CONFIG_SEED = "package config\n\nfunc Load() {}\n" + "".join(f"\n// filler {i}\n" for i in range(12)) + "\nfunc End() {}\n"


def _duplicate_function_branches(root: Path) -> None:
    """dev and the goal each add their own GetGitLabToken, far apart in the file."""
    _commit(root, "config.go", _CONFIG_SEED, "config seed")
    _g(root, "checkout", "-b", "goal/g2", "dev")
    _commit(
        root, "config.go",
        _CONFIG_SEED + "\nfunc GetGitLabToken() string { return secretStore() }\n",
        "goal: token through the secret store",
    )
    _g(root, "checkout", "dev")
    _commit(
        root, "config.go",
        _CONFIG_SEED.replace(
            "func Load() {}\n", "func Load() {}\n\nfunc GetGitLabToken() string { return load() }\n",
        ),
        "dev: token loader",
    )


def test_duplicate_function_merges_without_textual_conflict(room):
    """The hole E6 closes: git calls this merge clean, the result does not build."""
    room_id, root = room
    _duplicate_function_branches(root)

    res = git_ops.git_merge_branch(room_id, "goal/g2", target="dev", strategy=None)

    assert res["ok"] is True and not res.get("conflict"), res
    assert (root / "config.go").read_text().count("func GetGitLabToken(") == 2


def test_merge_preview_exposes_the_broken_result(room):
    room_id, root = room
    _duplicate_function_branches(root)
    dev_before = _g(root, "rev-parse", "dev")

    res = git_ops.git_merge_preview(room_id, "goal/g2", "dev")

    assert res["ok"] is True and res["sha"]
    assert _g(root, "rev-parse", "dev") == dev_before
    merged = _g(root, "show", f"{res['sha']}:config.go")
    assert merged.count("func GetGitLabToken(") == 2
