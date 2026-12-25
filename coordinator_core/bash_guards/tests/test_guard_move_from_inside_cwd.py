"""Removal of the current directory or its ancestors stays a warning."""

from __future__ import annotations

import time

import pytest

from coordinator_core.bash_guards._dc_git_misc import check_removal_from_cwd
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


def _ctx(out):
    return out["hookSpecificOutput"]["additionalContext"]


def _run(cmd, cwd, tool_name: str = "Bash"):
    return _enveloped(check_removal_from_cwd)(
        cmd, "s", payload={"tool_name": tool_name, "cwd": str(cwd), "tool_input": {"command": cmd}}
    )


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "sib").mkdir()
    return tmp_path


@pytest.mark.parametrize("tool,command", [
    ("Bash", "mv {a} {a}-new"),
    ("PowerShell", "Move-Item -Path '{a}' -Destination '{a}-new'"),
])
def test_a_plain_move_is_silent(tree, tool, command):
    assert _run(command.format(a=(tree / "a").as_posix()), tree / "a" / "b", tool) is None


def test_removal_after_changing_directory(tree):
    target = (tree / "a").as_posix()
    assert _run(f"cd {target} && rmdir {target}", tree) is not None
    assert _run(f"cd .. && rmdir {target}", tree / "a") is None


@pytest.mark.parametrize("src", ["a*", "$SRC", "$(pwd)", '`pwd`'])
def test_silent_on_non_literal_operand(tree, src):
    assert _run(f"rmdir {src}", tree / "a") is None


def test_cost_under_five_ms_per_call(tree) -> None:
    cmd = f"rmdir {(tree / 'a').as_posix()}"
    _run(cmd, tree / "a" / "b")
    n = 200
    t0 = time.process_time_ns()
    for _ in range(n):
        _run(cmd, tree / "a" / "b")
    per_call_ms = (time.process_time_ns() - t0) / 1e6 / n
    assert per_call_ms < 5.0


def test_compound_command_warns_before_earlier_segment_runs(tree) -> None:
    """The example-game-repo-3b shape: cwd inherited from an earlier call, mv after a commit in one call."""
    cwd = tree / "a" / "b"
    out = _run(f"git commit -m x && rmdir {(tree / 'a').as_posix()}", cwd)
    assert out is not None
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"


@pytest.mark.parametrize("cmd", ["rm -rf {a}", "rm -r -- {a}", "rmdir {a}"])
def test_remove_of_cwd_ancestor_warns(tree, cmd) -> None:
    out = _run(cmd.format(a=(tree / "a").as_posix()), tree / "a" / "b")
    assert out is not None and "remove" in _ctx(out)


def test_powershell_remove_item_warns(tree) -> None:
    out = _run(f"Remove-Item -Recurse -Force '{(tree / 'a').as_posix()}'", tree / "a" / "b", "PowerShell")
    assert out is not None and out["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_control_remove_sibling(tree) -> None:
    assert _run(f"rm -rf {(tree / 'sib').as_posix()}", tree / "a" / "b") is None
