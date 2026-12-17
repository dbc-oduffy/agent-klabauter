"""block-doctrine-guard-lowering: an agent never runs the break-glass or sets the doctrine level keys."""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards import block_doctrine_guard_lowering as guard
from coordinator_core.guard_messages.testing import envelope_of

KEY_EDITS = "coordinator.guard_level.guard-doctrine-surface-edits"
KEY_BASH = "coordinator.guard_level.guard-doctrine-surface-bash-write"


def _payload(cmd: str, tool_name: str = "Bash", **extra) -> dict:
    return {"tool_name": tool_name, "tool_input": {"command": cmd}, "session_id": "s", "cwd": "/repo", **extra}


def _denied(cmd: str, **extra) -> bool:
    out = envelope_of(guard.check(_payload(cmd, **extra)))
    return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "cmd",
    [
        "doctrine-guard-break-glass",
        "doctrine-guard-break-glass --restore",
        "doctrine-guard-break-glass --status",
        "doctrine-guard-break-glass.cmd",
        "coordinator\\bin\\doctrine-guard-break-glass.cmd --restore",
        "python3 coordinator/bin/doctrine-guard-break-glass.py --restore",
        "/usr/bin/python3 ~/.claude/bin/doctrine-guard-break-glass.py",
        "FOO=1 doctrine-guard-break-glass",
        "env FOO=1 doctrine-guard-break-glass",
        "cd /tmp && doctrine-guard-break-glass",
        "true; doctrine-guard-break-glass",
        "bash -c 'doctrine-guard-break-glass'",
        "sh -c \"cd x && python3 doctrine-guard-break-glass.py --restore\"",
        "python3 -c \"import subprocess; subprocess.run(['doctrine-guard-break-glass'])\"",
        f"machine-local set {KEY_EDITS} warn",
        f"machine-local set {KEY_BASH} off",
        f"machine-local unset {KEY_EDITS}",
        f"python3 coordinator/bin/machine-local.py set {KEY_EDITS} warn",
        f"machine-local.cmd set {KEY_EDITS} warn",
        f"bash -c 'machine-local set {KEY_EDITS} warn'",
    ],
)
def test_lowering_shapes_deny_for_every_agent_caller(cmd: str) -> None:
    assert _denied(cmd)
    assert _denied(cmd, agent_id="sub-1")


@pytest.mark.parametrize(
    "cmd",
    [
        f"machine-local get {KEY_EDITS}",
        f"machine-local has {KEY_EDITS}",
        f"python3 coordinator/bin/machine-local.py get {KEY_BASH}",
        "machine-local set coordinator.feature.doctrine_edit_gate off",
        "cat coordinator/bin/doctrine-guard-break-glass.py",
        "git diff -- coordinator/bin/doctrine-guard-break-glass.py",
        "python3 -m pytest coordinator/bin/tests/test_doctrine_guard_break_glass.py",
        "ls coordinator/bin",
        "echo hello",
    ],
)
def test_reads_and_unrelated_commands_stay_allowed(cmd: str) -> None:
    assert guard.check(_payload(cmd)) is None


def test_non_bash_tool_is_ignored() -> None:
    assert guard.check(_payload("doctrine-guard-break-glass", tool_name="Read")) is None


def test_unparseable_command_naming_the_script_denies() -> None:
    assert _denied("doctrine-guard-break-glass 'unterminated")


def test_guard_is_registered_disruptive_with_no_pm_exception() -> None:
    from coordinator_core import deny_registry as dr

    assert dr.GUARD_DENY_CLASS[guard.GUARD_NAME] == dr.DISRUPTIVE
    assert guard.GUARD_NAME not in dr.PM_RULED_EXCEPTIONS
