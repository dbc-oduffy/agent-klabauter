"""Grok EM/subagent split through `shim.decide`: `agent_id` selects the subagent limits, its absence the EM path.

The warm engine is stubbed to no verdict so the cold chain answers; no live engine is dialled.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.host_hooks import shim
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

_AGENT_ID = "a7889dad168f41aa5"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.fixture
def cold(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(shim, "_budgeted", lambda request, budget: ({}, False))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "warm"))
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (("init", "-q", "-b", "main"), ("remote", "add", "origin", "https://github.com/me/thing.git")):
        git_setup.run(["git", "-C", str(repo), *args], check=True, capture_output=True, creationflags=_NO_WINDOW)
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("u", encoding="utf-8")
    return repo


def _payload(repo: Path, tool_name: str, tool_input: dict, subagent: bool) -> dict:
    payload = {"hook_event_name": "PreToolUse", "session_id": "grok-split-s", "cwd": str(repo),
               "tool_name": tool_name, "tool_input": tool_input}
    if subagent:
        payload["agent_id"] = _AGENT_ID
    return payload


def _out(answer: dict) -> dict:
    return answer.get("hookSpecificOutput", {})


def test_shell_leg_git_clean_is_denied_for_the_subagent_and_the_em(cold) -> None:
    args = {"command": "git clean -fdx"}
    sub = _out(shim.decide("grok", _payload(cold, "run_command", args, subagent=True)))
    assert sub.get("permissionDecision") == "deny", sub
    em = shim.decide("grok", _payload(cold, "run_command", args, subagent=False))
    assert _out(em).get("permissionDecision") == "deny", em


def test_live_shape_child_payload_with_subagent_type_is_a_subagent_and_em_spawn_is_not(cold) -> None:
    child = {"hook_event_name": "PreToolUse", "session_id": "child-sess-1", "cwd": str(cold),
             "tool_name": "run_command", "tool_input": {"command": "git clean -fdx"}, "subagentType": "general"}
    assert _out(shim.decide("grok", child)).get("permissionDecision") == "deny"
    em = {"hook_event_name": "PreToolUse", "session_id": "em-sess-1", "cwd": str(cold),
          "tool_name": "spawn_subagent", "tool_input": {"subagent_type": "general", "prompt": "p"}}
    assert _out(shim.decide("grok", em)).get("permissionDecision") != "deny"
    em_shell = {**child, "session_id": "em-sess-1"}
    del em_shell["subagentType"]
    assert _out(shim.decide("grok", em_shell)).get("permissionDecision") == "deny"
