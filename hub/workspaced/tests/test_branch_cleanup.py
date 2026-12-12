"""internal design notes E4 — merged-branch listing and cleanup."""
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
    monkeypatch.setattr(git_ops, "chown_workspace_tree", lambda *_a, **_kw: None)
    room_id = "branch-cleanup-room"
    git_ops.git_init(room_id)
    root = tmp_path / room_id
    _g(root, "config", "user.name", "Test")
    _g(root, "config", "user.email", "test@example.com")
    _commit(root, "dev.txt", "dev seed\n", "dev: seed")
    return room_id, root


GOAL = "goal/g1"
TASK_IN_GOAL = "task/aaaa1111"
TASK_OPEN = "task/bbbb2222"


def _setup(root: Path) -> None:
    """goal ← task/a merged; goal merged into dev; task/b with its own commit."""
    _g(root, "checkout", "-b", GOAL, "dev")
    _g(root, "checkout", "-b", TASK_IN_GOAL, GOAL)
    _commit(root, "a.txt", "a\n", "task a")
    _g(root, "checkout", GOAL)
    _g(root, "merge", "--no-ff", TASK_IN_GOAL, "-m", "merge a")
    _g(root, "checkout", "dev")
    _g(root, "merge", "--no-ff", GOAL, "-m", "merge goal")
    _g(root, "checkout", "-b", TASK_OPEN, "dev")
    _commit(root, "b.txt", "b\n", "task b")
    _g(root, "checkout", "dev")


def _by_name(res: dict) -> dict:
    return {b["name"]: b for b in res["branches"]}


def test_merged_branches_report_where_the_work_is(room):
    room_id, root = room
    _setup(root)
    res = git_ops.git_merged_branches(
        room_id, {GOAL: "dev", TASK_IN_GOAL: GOAL, TASK_OPEN: "dev"}, "dev",
    )
    got = _by_name(res)
    assert "dev" not in got and "main" not in got
    assert got[GOAL]["merged_into"] == "dev"
    assert got[TASK_IN_GOAL]["merged_into"] == GOAL
    assert got[TASK_OPEN]["merged_into"] is None
    assert res["working_sha"] == _g(root, "rev-parse", "dev")


def test_merged_into_working_branch_when_base_is_gone(room):
    room_id, root = room
    _setup(root)
    git_ops.git_discard_branch(room_id, GOAL, "dev")
    got = _by_name(git_ops.git_merged_branches(room_id, {TASK_IN_GOAL: GOAL}, "dev"))
    assert got[TASK_IN_GOAL]["merged_into"] == "dev"


def test_discard_merged_deletes_with_backup_and_keeps_the_rest(room):
    room_id, root = room
    _setup(root)
    res = git_ops.git_discard_merged_branches(
        room_id,
        {GOAL: "dev", TASK_IN_GOAL: GOAL, TASK_OPEN: "dev", "dev": None, "task/none": "dev"},
        "dev",
    )
    assert res["ok"], res
    assert set(res["deleted"]) == {GOAL, TASK_IN_GOAL}
    kept = {k["name"]: k["reason"] for k in res["kept"]}
    assert kept == {TASK_OPEN: "not_merged", "dev": "protected", "task/none": "gone"}
    for name in (GOAL, TASK_IN_GOAL):
        assert _g(root, "rev-parse", "--verify", res["backup_refs"][name])
        assert not git_ops.git_branch_exists(room_id, name)
    assert git_ops.git_branch_exists(room_id, TASK_OPEN)


def test_discard_merged_rechecks_new_commits(room):
    """A branch that got a commit after the dry run is not deleted."""
    room_id, root = room
    _setup(root)
    _g(root, "checkout", TASK_IN_GOAL)
    _commit(root, "late.txt", "late\n", "late work")
    _g(root, "checkout", "dev")
    res = git_ops.git_discard_merged_branches(room_id, {TASK_IN_GOAL: GOAL}, "dev")
    assert res["deleted"] == []
    assert res["kept"] == [{"name": TASK_IN_GOAL, "reason": "not_merged"}]


def test_discard_merged_steps_off_a_checked_out_branch(room):
    room_id, root = room
    _setup(root)
    _g(root, "checkout", GOAL)
    res = git_ops.git_discard_merged_branches(room_id, {GOAL: "dev"}, "dev")
    assert res["deleted"] == [GOAL]
    assert _g(root, "rev-parse", "--abbrev-ref", "HEAD") == "dev"


def test_branch_held_by_a_worktree_is_flagged_and_kept(room, tmp_path):
    room_id, root = room
    _setup(root)
    wt = tmp_path / "wt-a"
    _g(root, "worktree", "add", str(wt), TASK_IN_GOAL)
    got = _by_name(git_ops.git_merged_branches(room_id, {TASK_IN_GOAL: GOAL}, "dev"))
    assert got[TASK_IN_GOAL]["worktree"] is True
    res = git_ops.git_discard_merged_branches(room_id, {TASK_IN_GOAL: GOAL}, "dev")
    assert res["kept"] == [{"name": TASK_IN_GOAL, "reason": "worktree"}]
