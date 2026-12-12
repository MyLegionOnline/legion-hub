"""internal design notes E6 — checks on the merge result.

``git_merge_preview`` builds the commit a merge would give without moving a
ref; ``run_merge_preview_checks`` runs the room's declared checks on it in a
throwaway worktree and cleans up after itself.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app import checks, git_ops
from app.task_tree import planned_tree_path

_CFG = ["-c", "core.autocrlf=false"]


def _g(root: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *_CFG, "-C", str(root), *args], capture_output=True, text=True, check=check)
    return r.stdout.strip()


def _commit(root: Path, path: str, text: str, message: str) -> None:
    (root / path).write_text(text)
    _g(root, "add", "-A")
    _g(root, "commit", "-m", message)


@pytest.fixture
def room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(git_ops, "WORKSPACE_DATA_DIR", tmp_path)
    monkeypatch.setattr(git_ops, "chown_workspace_tree", lambda *_a, **_kw: None)
    monkeypatch.setattr(git_ops, "_hand_over_tree", lambda *_a, **_kw: None)
    room_id = "merge-preview-room"
    git_ops.git_init(room_id)
    root = tmp_path / room_id
    _g(root, "config", "user.name", "Test")
    _g(root, "config", "user.email", "test@example.com")
    _commit(root, "dev.txt", "dev seed\n", "dev: seed")
    return room_id, root


_SEED = "package config\n\nfunc Load() {}\n" + "".join(f"\n// filler {i}\n" for i in range(12)) + "\nfunc End() {}\n"
_ONE_TOKEN_FN = "test $(grep -c 'func GetGitLabToken(' config.go) -le 1"


def _duplicate_function(root: Path) -> None:
    _commit(root, "config.go", _SEED, "config seed")
    _g(root, "checkout", "-b", "goal/g2", "dev")
    _commit(root, "config.go", _SEED + "\nfunc GetGitLabToken() string { return secretStore() }\n", "goal side")
    _g(root, "checkout", "dev")
    _commit(
        root, "config.go",
        _SEED.replace("func Load() {}\n", "func Load() {}\n\nfunc GetGitLabToken() string { return load() }\n"),
        "dev side",
    )


def _declare(monkeypatch, *specs: dict) -> None:
    monkeypatch.setattr(checks, "get_checks", lambda room_id, tree=None: list(specs))


def _exec_for_tree(root: Path, seen: list[str]):
    def factory(name: str):
        directory = planned_tree_path(root, name)

        async def exec_fn(cmd, timeout_sec, env=None):
            seen.append(name)
            r = subprocess.run(cmd, cwd=directory, capture_output=True, text=True, timeout=timeout_sec)
            return {"exit_code": r.returncode, "stdout": r.stdout, "stderr": r.stderr, "timed_out": False}

        return exec_fn

    return factory


def _preview_refs(root: Path) -> str:
    return _g(root, "for-each-ref", "refs/legion/preview/")


def _trees(root: Path) -> list[str]:
    wt = root / ".legion" / "wt"
    return sorted(p.name for p in wt.iterdir()) if wt.is_dir() else []


# ── git_merge_preview ────────────────────────────────────────────────────────

def test_preview_is_a_merge_commit_of_both_tips(room):
    room_id, root = room
    _duplicate_function(root)
    dev, goal = _g(root, "rev-parse", "dev"), _g(root, "rev-parse", "goal/g2")
    head = _g(root, "symbolic-ref", "HEAD")

    res = git_ops.git_merge_preview(room_id, "goal/g2", "dev")

    assert res["ok"] and res["tips"] == [dev, goal]
    assert _g(root, "rev-list", "--parents", "-n1", res["sha"]).split()[1:] == [dev, goal]
    assert _g(root, "rev-parse", res["ref"]) == res["sha"]
    assert _g(root, "rev-parse", "dev") == dev and _g(root, "symbolic-ref", "HEAD") == head
    assert git_ops.git_drop_merge_preview(room_id, res["ref"])["ok"]
    assert _preview_refs(root) == ""


def test_preview_reports_a_textual_conflict(room):
    room_id, root = room
    _g(root, "checkout", "-b", "task/x", "dev")
    _commit(root, "dev.txt", "task\n", "task edit")
    _g(root, "checkout", "dev")
    _commit(root, "dev.txt", "dev\n", "dev edit")

    res = git_ops.git_merge_preview(room_id, "task/x", "dev")

    assert res["ok"] is False and res["conflict"] is True
    assert res["conflict_files"] == ["dev.txt"]
    assert _preview_refs(root) == ""
    # The strategy the real merge uses settles it.
    theirs = git_ops.git_merge_preview(room_id, "task/x", "dev", strategy="theirs")
    assert theirs["ok"] and _g(root, "show", f"{theirs['sha']}:dev.txt") == "task"


def test_preview_of_a_merged_branch_has_nothing_to_check(room):
    room_id, root = room
    _g(root, "branch", "task/old", "dev")
    res = git_ops.git_merge_preview(room_id, "task/old", "dev")
    assert res["ok"] and res["already_merged"] and res["sha"] is None


def test_preview_of_a_missing_branch_fails(room):
    room_id, _ = room
    res = git_ops.git_merge_preview(room_id, "task/none", "dev")
    assert res["ok"] is False and not res["conflict"] and "does not exist" in res["stderr"]


def test_stale_previews_are_swept(room, monkeypatch):
    room_id, root = room
    _duplicate_function(root)
    old = git_ops.git_merge_preview(room_id, "goal/g2", "dev")
    git_ops.preview_tree_add(room_id, old["id"], old["sha"])
    later = int(old["id"].split("-")[0]) + git_ops._PREVIEW_STALE_S + 10
    monkeypatch.setattr(git_ops.time, "time", lambda: float(later))

    fresh = git_ops.git_merge_preview(room_id, "goal/g2", "dev")

    assert _g(root, "for-each-ref", "--format=%(refname)", "refs/legion/preview/") == fresh["ref"]
    assert _trees(root) == []


# ── run_merge_preview_checks ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_checks_fail_on_a_clean_merge_that_breaks_the_build(room, monkeypatch):
    room_id, root = room
    _duplicate_function(root)
    dev = _g(root, "rev-parse", "dev")
    _declare(monkeypatch, {"name": "one-token-fn", "command": _ONE_TOKEN_FN, "quick": True})
    seen: list[str] = []

    out = await checks.run_merge_preview_checks(
        room_id, "goal/g2", "dev", "quick", 60, exec_for_tree=_exec_for_tree(root, seen),
    )

    assert out["preview"]["ok"] and out["preview"]["tips"][0] == dev
    assert out["checks"]["ran"] is True and out["checks"]["passed"] is False
    assert out["checks"]["results"][0]["name"] == "one-token-fn"
    assert seen and seen[0].startswith("pv-")
    # Nothing moved, nothing left behind.
    assert _g(root, "rev-parse", "dev") == dev
    assert _preview_refs(root) == "" and _trees(root) == []
    assert "pv-" not in _g(root, "worktree", "list")


@pytest.mark.asyncio
async def test_checks_pass_on_a_good_merge(room, monkeypatch):
    room_id, root = room
    _g(root, "checkout", "-b", "task/ok", "dev")
    _commit(root, "feature.txt", "feature\n", "task work")
    _g(root, "checkout", "dev")
    _commit(root, "other.txt", "other\n", "dev work")
    _declare(monkeypatch, {"name": "both", "command": "test -f feature.txt && test -f other.txt"})

    out = await checks.run_merge_preview_checks(
        room_id, "task/ok", "dev", "quick", 60, exec_for_tree=_exec_for_tree(root, []),
    )

    assert out["checks"]["ran"] and out["checks"]["passed"], out
    assert _preview_refs(root) == "" and _trees(root) == []


@pytest.mark.asyncio
async def test_no_declared_checks_builds_no_tree(room, monkeypatch):
    room_id, root = room
    _duplicate_function(root)
    _declare(monkeypatch)
    seen: list[str] = []

    out = await checks.run_merge_preview_checks(
        room_id, "goal/g2", "dev", "quick", 60, exec_for_tree=_exec_for_tree(root, seen),
    )

    assert out["checks"]["ran"] is False and out["checks"]["passed"] is True
    assert seen == [] and _preview_refs(root) == "" and _trees(root) == []


@pytest.mark.asyncio
async def test_conflict_runs_no_checks(room, monkeypatch):
    room_id, root = room
    _g(root, "checkout", "-b", "task/x", "dev")
    _commit(root, "dev.txt", "task\n", "task edit")
    _g(root, "checkout", "dev")
    _commit(root, "dev.txt", "dev\n", "dev edit")
    _declare(monkeypatch, {"name": "any", "command": "true"})
    seen: list[str] = []

    out = await checks.run_merge_preview_checks(
        room_id, "task/x", "dev", "quick", 60, exec_for_tree=_exec_for_tree(root, seen),
    )

    assert out["preview"]["conflict"] is True and out["checks"] is None and seen == []


@pytest.mark.asyncio
async def test_checks_are_read_from_the_shared_tree(room, monkeypatch):
    """A branch cannot drop a check on its way in: the declaration comes from the working tree."""
    room_id, root = room
    _duplicate_function(root)
    asked: list = []

    def fake_get_checks(room_id, tree=None):
        asked.append(tree)
        return [{"name": "one-token-fn", "command": _ONE_TOKEN_FN}]

    monkeypatch.setattr(checks, "get_checks", fake_get_checks)
    await checks.run_merge_preview_checks(
        room_id, "goal/g2", "dev", "full", 60, exec_for_tree=_exec_for_tree(root, []),
    )
    assert asked and all(t is None for t in asked)


@pytest.mark.asyncio
async def test_merge_with_preview_tips_refuses_a_moved_target(room, monkeypatch):
    room_id, root = room
    _duplicate_function(root)
    _declare(monkeypatch)
    out = await checks.run_merge_preview_checks(
        room_id, "goal/g2", "dev", "quick", 60, exec_for_tree=_exec_for_tree(root, []),
    )
    _commit(root, "late.txt", "late\n", "dev moved during the checks")

    res = git_ops.git_merge_branch(
        room_id, "goal/g2", target="dev", strategy=None, expected_tips=tuple(out["preview"]["tips"]),
    )

    assert res["ok"] is False and res.get("stale") is True
