"""Guards that fire on a Bash payload fire on the same command under the
PowerShell tool name (BX-17 live-fire FAILs)."""

from __future__ import annotations

import os

import pytest

from coordinator_core import machine_profile as mp
from coordinator_core.bash_guards import (
    _write_bump_sink_shapes as sinks,
    block_approval_sentinel_creation,
    guard_head_tail_rewrite,
)
from coordinator_core.bash_guards import _dialect
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path

TOOLS = ("Bash", "PowerShell")
GATE_ENV = "MACHINE_LOCAL_COORDINATOR_FEATURE_DOCTRINE_EDIT_GATE"


def _payload(tool, cmd, tmp_path):
    return {
        "tool_name": tool,
        "tool_input": {"command": cmd},
        "cwd": str(tmp_path),
        "session_id": "parity-" + tool,
    }


def _ctx(result):
    return (envelope_of(result) or {}).get("hookSpecificOutput", {}).get("additionalContext", "")


def test_head_pipe_advises(tmp_path: Path) -> None:
    tool = "PowerShell"
    dialect = _dialect.dialect_from_tool_name(tool)
    result = guard_head_tail_rewrite.check_head_tail_plumbing_rewrite(
        "cat CLAUDE.md | head -5",
        "parity-" + tool,
        dialect=dialect,
        payload=_payload(tool, "cat CLAUDE.md | head -5", tmp_path),
    )
    result = envelope_of(result)
    assert result is not None
    assert "updatedInput" not in result["hookSpecificOutput"]
    assert "Select-Object" in _ctx(result)


@pytest.mark.parametrize("target", [r"C:\zz\p.txt", "C:/zz/p.txt"])
def test_powershell_redirect_is_a_write_sink(target) -> None:
    tokens = ["echo", "hi", ">", target]
    assert sinks.extract_write_sink_targets_powershell(tokens, "echo") == [target]
    assert sinks.extract_write_sink_targets_powershell(["echo", "hi", ">>" + target], "echo") == [target]
    assert sinks.extract_write_sink_targets_powershell(["echo", "hi", "2>&1"], "echo") == []
    assert sinks.extract_write_sink_targets_powershell(["echo", ">", "$null"], "echo") == []


@pytest.fixture()
def author_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reg = tmp_path / "reg"
    reg.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    for key in list(os.environ):
        if key.startswith("MACHINE_LOCAL_COORDINATOR_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_MACHINE_PROFILE", "author")
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL", "strict")
    mp.reset_cache()
    yield
    mp.reset_cache()


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize(
    "cmd",
    [
        "touch .coordinator-doctrine-edit-approved",
        "touch /nonexistent-zzz-bx17/.coordinator-doctrine-edit-approved",
    ],
)
def test_approval_sentinel_denies_when_gate_on_and_allows_when_off(
    tool, cmd, author_box, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = _payload(tool, cmd, tmp_path)
    mp.reset_cache()
    result = envelope_of(block_approval_sentinel_creation.check(payload))
    # block-approval-sentinel-creation is ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403).
    assert result["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "approval sentinel" in result["hookSpecificOutput"]["additionalContext"]
    monkeypatch.setenv(GATE_ENV, "off")
    mp.reset_cache()
    assert block_approval_sentinel_creation.check(payload) is None
