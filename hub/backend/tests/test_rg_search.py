"""grep and find_file run ripgrep in the room container.

Plain ``grep -e`` is BRE: ``a|b``, ``(x)?`` and ``\\d`` were matched literally,
so a valid Python pattern silently returned "No matches"; ``grep -r`` also
walked node_modules and .git, filling the 20-result cap with vendored files.
"""
from __future__ import annotations

import shutil
import subprocess
from unittest.mock import AsyncMock, patch

import pytest

from app.core.tools._find_file import _find_in_container, rg_files_command
from app.core.tools._grep import _grep_in_container, rg_command


def _value_after(cmd: list[str], flag: str) -> list[str]:
    return [cmd[i + 1] for i, part in enumerate(cmd[:-1]) if part == flag]


def test_rg_command_passes_pattern_verbatim_with_explicit_path():
    cmd = rg_command(r"create(ClientID)?Job\(|x=\d+", None, "", "content")
    assert cmd[0] == "rg"
    assert _value_after(cmd, "-e") == [r"create(ClientID)?Job\(|x=\d+"]
    # rg reads stdin when given no path; the path follows "--".
    assert cmd[-2:] == ["--", "."]
    assert "-n" in cmd and "-l" not in cmd
    assert {"!.git/", "!.legion/wt/"} <= set(_value_after(cmd, "-g"))


def test_rg_command_files_mode_glob_and_prefix():
    cmd = rg_command("TODO", "src/**/*.ts", "src", "files")
    assert "-l" in cmd and "-n" not in cmd
    assert "*.ts" in _value_after(cmd, "-g")
    assert cmd[-2:] == ["--", "src"]


def test_rg_command_bare_star_glob_is_not_whitelisted():
    # An rg whitelist glob matching a directory overrides .gitignore.
    cmd = rg_command("x", "src/**", "", "files")
    assert "*" not in _value_after(cmd, "-g")


def _exec_result(stdout: str, exit_code: int) -> AsyncMock:
    return AsyncMock(return_value={"stdout": stdout, "stderr": "", "exit_code": exit_code})


@pytest.mark.asyncio
async def test_grep_in_container_normalizes_and_filters_dirs():
    out = "./src/a.ts:1:useEffect\n./lib/b.ts:2:useEffect\n"
    with patch("app.core.workspaced_client.exec_in_workspace", _exec_result(out, 0)) as ex:
        res = await _grep_in_container("r", "useEffect", "src/**/*.ts", "", "content", 30)
    assert ex.await_args.args[1][0] == "rg"
    assert res.splitlines() == ["src/a.ts:1:useEffect"]


@pytest.mark.asyncio
async def test_grep_in_container_no_match_and_rejected_pattern():
    with patch("app.core.workspaced_client.exec_in_workspace", _exec_result("", 1)):
        assert "No matches" in await _grep_in_container("r", "zzz", None, "", "files", 20)
    # look-around: rg exits 2 with no output → None, the Python fallback runs.
    with patch("app.core.workspaced_client.exec_in_workspace", _exec_result("", 2)):
        assert await _grep_in_container("r", "a(?=b)", None, "", "files", 20) is None
    # rg missing in an old image.
    with patch("app.core.workspaced_client.exec_in_workspace", _exec_result("", 127)):
        assert await _grep_in_container("r", "a", None, "", "files", 20) is None
    # Partial result (an unreadable file) is still used.
    with patch("app.core.workspaced_client.exec_in_workspace", _exec_result("./a.py\n", 2)):
        assert await _grep_in_container("r", "a", None, "", "files", 20) == "a.py"


def test_rg_files_command_has_no_shell():
    cmd = rg_files_command("it's.py", "/workspace/src")
    assert cmd[:2] == ["rg", "--files"]
    assert "bash" not in cmd
    assert "it's.py" in _value_after(cmd, "-g")
    assert cmd[-2:] == ["--", "/workspace/src"]


@pytest.mark.asyncio
async def test_find_in_container_strips_prefix_and_caps():
    out = "\n".join(f"/workspace/src/f{i}.py" for i in range(12))
    with patch("app.core.workspaced_client.exec_in_workspace", _exec_result(out, 0)):
        res = await _find_in_container("r", "*.py", "/workspace")
    lines = res.splitlines()
    assert lines[0] == "src/f0.py"
    assert len([line for line in lines if line.startswith("src/")]) == 10
    assert "showing first 10" in lines[-1]


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_rg_command_against_real_tree(tmp_path):
    (tmp_path / ".gitignore").write_text("node_modules/\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("createJob(1); x=42\n")
    (tmp_path / "src" / "b.py").write_text("createClientIDJob(2)\n")
    (tmp_path / "node_modules" / "lib").mkdir(parents=True)
    (tmp_path / "node_modules" / "lib" / "c.py").write_text("createJob(3)\n")
    (tmp_path / ".legion" / "wt" / "t1").mkdir(parents=True)
    (tmp_path / ".legion" / "wt" / "t1" / "d.py").write_text("createJob(4)\n")

    def run(cmd: list[str]) -> list[str]:
        proc = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)
        assert proc.returncode in (0, 1), proc.stderr
        return proc.stdout.splitlines()

    assert run(rg_command(r"create(ClientID)?Job\(", "**/*.py", "", "files")) == [
        "./src/a.py", "./src/b.py",
    ]
    assert run(rg_command(r"x=\d+", None, "", "content")) == ["./src/a.py:1:createJob(1); x=42"]
    assert run(rg_files_command("c.py", str(tmp_path))) == []
