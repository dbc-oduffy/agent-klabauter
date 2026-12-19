"""hooks.preuse_bash_bulk_cpu_priority: the rewrite for bulk commands, the commands left alone, and the envelope shape."""

from __future__ import annotations

import shutil

import pytest

from coordinator_core.hooks import preuse_bash_bulk_cpu_priority as mod

PS = mod.PS_PREFIX


@pytest.fixture(autouse=True)
def _nice_on_path(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/nice")


def _call(tool: str, command: str, **extra) -> dict:
    return mod._handler({"payload": {"tool_name": tool, "tool_input": {"command": command, **extra}}})


def test_python_script_gets_nice_with_full_tool_input() -> None:
    out = _call("Bash", "python3 script.py", description="d", timeout=5)
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert "permissionDecision" not in hso
    assert hso["updatedInput"] == {"command": "nice -n 10 python3 script.py", "description": "d", "timeout": 5}


def test_powershell_gets_below_normal_prefix() -> None:
    out = _call("PowerShell", "python -m pytest tests")
    assert out["hookSpecificOutput"]["updatedInput"]["command"] == PS + "python -m pytest tests"


def test_env_prefix_and_cd_segment_are_skipped() -> None:
    assert mod.rewrite("Bash", "OMP=4 pytest -q") == "OMP=4 nice -n 10 pytest -q"
    assert mod.rewrite("Bash", "cd src && pytest -q") == "cd src && nice -n 10 pytest -q"


@pytest.mark.parametrize("command", [
    "ls -la",
    "./Build.sh Editor",
    "nice -n 5 python3 script.py",
    "UnrealBuildTool Foo",
    "python3 -c 'print(1)'",
    "echo hi | python3 x.py",
])
def test_other_commands_are_left_alone(command: str) -> None:
    assert _call("Bash", command) == {}


def test_bash_without_nice_on_path_is_unchanged_but_powershell_is_lowered(monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert _call("Bash", "python3 script.py") == {}
    assert _call("PowerShell", "python3 script.py")["hookSpecificOutput"]["updatedInput"]["command"] == PS + "python3 script.py"


@pytest.mark.parametrize("payload", [{}, {"tool_name": "Bash"}, {"tool_name": "Bash", "tool_input": None},
                                     {"tool_name": "Read", "tool_input": {"command": "pytest"}},
                                     {"tool_name": "Bash", "tool_input": {"command": 5}}])
def test_malformed_or_other_tool_fails_open(payload: dict) -> None:
    assert mod._handler({"payload": payload}) == {}


@pytest.mark.parametrize("command, expected", [
    ("env FOO=1 pytest -q", "nice -n 10 env FOO=1 pytest -q"),
    ("env -u HOME pytest -q", "nice -n 10 env -u HOME pytest -q"),
    ("with-suite-mutex lock -- pytest -q", "with-suite-mutex lock -- nice -n 10 pytest -q"),
    ("with-suite-mutex lock -- env A=1 python3 s.py", "with-suite-mutex lock -- nice -n 10 env A=1 python3 s.py"),
])
def test_env_and_suite_mutex_wrappers_are_skipped_to_the_command(command: str, expected: str) -> None:
    assert mod.rewrite("Bash", command) == expected


@pytest.mark.parametrize("command", ["env FOO=1", "with-suite-mutex lock pytest", "env FOO=1 ls"])
def test_wrapper_without_a_bulk_command_is_left_alone(command: str) -> None:
    assert mod.rewrite("Bash", command) is None


def test_powershell_env_assignments_are_skipped_before_classification() -> None:
    assert mod.rewrite("PowerShell", "$env:A='1'; pytest -q") == PS + "$env:A='1'; pytest -q"
    assert mod.rewrite("PowerShell", "$env:A='1'; ls") is None
