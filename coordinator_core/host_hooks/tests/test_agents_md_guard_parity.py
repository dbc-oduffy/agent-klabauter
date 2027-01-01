"""End-to-end parity of the doctrine guards for CLAUDE.md and AGENTS.md through the host entry points.

Drives `tool_policy.evaluate` (warm route) and `cold_chain.evaluate` at default arguments with shell,
Write, Edit and apply_patch payloads in a tmp git repo, for an EM and a dispatched caller, with the
approval sentinel absent, fresh and stale.
"""
from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core import _repo_root_probe
from coordinator_core.host_hooks import cold_chain, tool_policy
from coordinator_core.write_guards._doctrine_edit_sentinel import FRESH_SECONDS, SENTINEL_BASENAME

NAMES = ("CLAUDE.md", "AGENTS.md")
CALLERS = ("em", "dispatched")
SENTINELS = ("absent", "fresh", "stale")
DISPATCHED_AGENT_ID = "a8e9fb9026be26bff"
WRITE_KINDS = ("write", "edit", "patch_add", "patch_update", "patch_move", "shell_append")
ALL_KINDS = WRITE_KINDS + ("shell_read",)


def _patch(cwd: str, body: str) -> dict:
    return {"tool_name": "apply_patch", "cwd": cwd,
            "tool_input": {"command": f"*** Begin Patch\n{body}\n*** End Patch"}}


def _payload(repo, name: str, caller: str, kind: str) -> dict:
    cwd = str(repo)
    target = str(repo / name)
    # invariant: the shell guard dedupes its advisory per (session, shape) in the git dir, so each name gets its own session.
    base = {"cwd": cwd, "session_id": f"s-parity-{name}"}
    if caller == "dispatched":
        base["agent_id"] = DISPATCHED_AGENT_ID
    shapes = {
        "write": {"tool_name": "Write", "tool_input": {"file_path": target, "content": "x\n"}},
        "edit": {"tool_name": "Edit", "tool_input": {"file_path": target, "old_string": "a", "new_string": "c"}},
        "patch_add": _patch(cwd, f"*** Add File: {name}\n+x"),
        "patch_update": _patch(cwd, f"*** Update File: {name}\n@@\n-a\n+c\n b"),
        "patch_move": _patch(cwd, f"*** Update File: moved.txt\n*** Move to: {name}\n@@\n-a\n+c\n b"),
        "shell_append": {"tool_name": "Bash", "tool_input": {"command": f"echo hi >> {name}"}},
        "shell_read": {"tool_name": "Bash", "tool_input": {"command": f"echo \"$(wc -l < {name})\"; claude --version"}},
    }
    return {**base, **shapes[kind]}


def _arm(repo, state: str) -> None:
    sentinel = repo / ".git" / SENTINEL_BASENAME
    if sentinel.exists():
        sentinel.unlink()
    if state == "absent":
        return
    sentinel.write_text("", encoding="utf-8")
    if state == "stale":
        old = time.time() - FRESH_SECONDS - 600
        os.utime(sentinel, (old, old))


def _canon(result) -> str:
    text = json.dumps(result, sort_keys=True, default=str)
    for name in NAMES:
        text = text.replace(name, "<doc>")
    return text


def _denied(result) -> bool:
    return isinstance(result, dict) and result.get("permissionDecision") == "deny"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    for name in (*NAMES, "moved.txt"):
        (tmp_path / name).write_text("a\nb\n", encoding="utf-8")
    for _guard in ("EDITS", "BASH-WRITE"):  # the shipped default is warn; these rows test the operator's strict level
        monkeypatch.setenv(f"MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL_GUARD-DOCTRINE-SURFACE-{_guard}", "strict")
    monkeypatch.chdir(tmp_path)
    _repo_root_probe.reset_repo_root_memo()
    yield tmp_path
    _repo_root_probe.reset_repo_root_memo()


def _warm(repo, name, caller, kind, state):
    _arm(repo, state)
    return tool_policy.evaluate(_payload(repo, name, caller, kind))


@pytest.mark.parametrize("state", SENTINELS)
@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("kind", ALL_KINDS)
def test_warm_outcome_is_equal_after_replacing_the_name(repo, kind, caller, state):
    claude = _warm(repo, "CLAUDE.md", caller, kind, state)
    agents = _warm(repo, "AGENTS.md", caller, kind, state)
    assert _canon(agents) == _canon(claude)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("kind", WRITE_KINDS)
@pytest.mark.parametrize("state", ("absent", "stale"))
def test_every_write_is_denied_without_a_fresh_sentinel(repo, name, caller, kind, state):
    assert _denied(_warm(repo, name, caller, kind, state))


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("kind", WRITE_KINDS)
def test_fresh_sentinel_admits_an_em_and_never_a_dispatched_caller(repo, name, kind):
    assert not _denied(_warm(repo, name, "em", kind, "fresh"))
    assert _denied(_warm(repo, name, "dispatched", kind, "fresh"))


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("state", SENTINELS)
def test_a_read_only_shell_command_is_allowed(repo, name, caller, state):
    assert _warm(repo, name, caller, "shell_read", state) == {}


@pytest.mark.parametrize("state", SENTINELS)
def test_a_dispatched_nested_edit_is_denied_for_both_names(repo, state):
    (repo / "sub").mkdir()
    results = {}
    for name in NAMES:
        (repo / "sub" / name).write_text("a\nb\n", encoding="utf-8")
        _arm(repo, state)
        payload = _payload(repo, name, "dispatched", "edit")
        payload["tool_input"]["file_path"] = str(repo / "sub" / name)
        results[name] = tool_policy.evaluate(payload)
    assert _denied(results["CLAUDE.md"])
    assert _canon(results["AGENTS.md"]) == _canon(results["CLAUDE.md"])


@pytest.mark.parametrize("state", SENTINELS)
@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("kind", ALL_KINDS)
def test_cold_chain_outcome_is_equal_and_holds_no_doctrine_deny(repo, kind, caller, state):
    outcomes = []
    for name in NAMES:
        _arm(repo, state)
        outcomes.append(cold_chain.evaluate(_payload(repo, name, caller, kind)))
    assert _canon(outcomes[1]) == _canon(outcomes[0])
    assert not any(_denied(outcome) for outcome in outcomes)
