"""Both subagent plan-body guards answer a named agent type without walking the plugin trees.

Drives each guard's `check()` with the real `resolve_roster` over an on-disk content root and an
on-disk plugins tree, counting plugin walks.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.bash_guards import block_subagent_plan_body_bash_write as bash_guard
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.hooks import block_unenumerated_agent_type as roster_mod
from coordinator_core.write_guards import block_subagent_plan_body_write as write_guard

_PLAN = "docs/plans/2026-12-22-x.md"
_GUARDS = ("bash", "write")
_KNOWN = ("coordinator:policyrole", "coordinator:agentrole", "general-purpose")


@pytest.fixture
def walks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list:
    """An on-disk roster (policy, agents, one plugin agent); returns the list of plugin walks."""
    coordinator = tmp_path / "content" / "coordinator"
    (coordinator / "agents").mkdir(parents=True)
    (coordinator / "subagent-sandbox-policy.yaml").write_text(
        "report_sidecar:\n  - coordinator:policyrole\n", encoding="utf-8"
    )
    (coordinator / "agents" / "agentrole.md").write_text("---\nname: agentrole\n---\n", encoding="utf-8")
    plugin_agents = tmp_path / "home" / ".claude" / "plugins" / "repo" / "myplug" / "agents"
    plugin_agents.mkdir(parents=True)
    (plugin_agents / "helper.md").write_text("---\nname: helper\n---\n", encoding="utf-8")

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("COORDINATOR_OVERRIDE_SUBAGENT_PLAN_BODY", raising=False)
    monkeypatch.setattr(roster_mod, "read_content_root", lambda: str(tmp_path / "content"))
    for guard in (bash_guard, write_guard):
        monkeypatch.setattr(guard, "resolve_roster", guard._UNRESOLVED)

    seen: list = []
    real_walk = roster_mod._load_plugin_roster

    def counting_walk(home):
        seen.append(home)
        return real_walk(home)

    monkeypatch.setattr(roster_mod, "_load_plugin_roster", counting_walk)
    return seen


def _verdict(name: str, subagent_type: str, root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    guard = bash_guard if name == "bash" else write_guard
    git_root_attr = "resolve_git_root" if name == "bash" else "_resolve_git_root"
    monkeypatch.setattr(guard, git_root_attr, lambda cwd: str(root))
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda git_root, agent_id: subagent_type)
    monkeypatch.setattr(guard, "_write_block_log", lambda *a, **kw: None)
    payload = {"cwd": str(root), "agent_id": "deadbeef0123", "session_id": "sess-12345678"}
    if name == "bash":
        payload.update(tool_name="Bash", tool_input={"command": f'echo "x" >> {_PLAN}'})
        result = envelope_of(guard.check(payload))
    else:
        payload.update(tool_name="Edit", tool_input={"file_path": _PLAN, "old_string": "x", "new_string": "y"})
        result = guard.check(payload)
    if result is None:
        return "allow"
    return result["hookSpecificOutput"]["permissionDecision"]


@pytest.mark.parametrize("subagent_type", _KNOWN)
@pytest.mark.parametrize("name", _GUARDS)
def test_named_type_allows_without_a_plugin_walk(name, subagent_type, walks, tmp_path, monkeypatch):
    assert _verdict(name, subagent_type, tmp_path, monkeypatch) == "allow"
    assert walks == []


@pytest.mark.parametrize("subagent_type, expected", [("myplug:helper", "allow"), ("hookprobe-named", "deny")])
@pytest.mark.parametrize("name", _GUARDS)
def test_unnamed_type_gets_the_full_roster(name, subagent_type, expected, walks, tmp_path, monkeypatch):
    assert _verdict(name, subagent_type, tmp_path, monkeypatch) == expected
    assert len(walks) == 1


def _break_source(broken: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator = tmp_path / "content" / "coordinator"
    policy = coordinator / "subagent-sandbox-policy.yaml"
    if broken == "content-root-unresolved":
        monkeypatch.setattr(roster_mod, "read_content_root", lambda: "")
    elif broken == "policy-missing":
        policy.unlink()
    elif broken == "policy-unreadable":
        policy.write_text("report_sidecar: [unclosed\n", encoding="utf-8")
    else:
        (coordinator / "agents" / "agentrole.md").unlink()
        (coordinator / "agents").rmdir()


@pytest.mark.parametrize(
    "broken", ["content-root-unresolved", "policy-missing", "policy-unreadable", "agents-missing"]
)
@pytest.mark.parametrize("subagent_type", ["general-purpose", "hookprobe-named"])
@pytest.mark.parametrize("name", _GUARDS)
def test_failing_source_still_allows(name, subagent_type, broken, walks, tmp_path, monkeypatch):
    _break_source(broken, tmp_path, monkeypatch)
    assert _verdict(name, subagent_type, tmp_path, monkeypatch) == "allow"


@pytest.mark.parametrize("name", _GUARDS)
def test_replaced_resolve_roster_is_the_whole_answer(name, walks, tmp_path, monkeypatch):
    guard = bash_guard if name == "bash" else write_guard
    monkeypatch.setattr(guard, "resolve_roster", lambda: (frozenset({"other"}), None))
    assert _verdict(name, "general-purpose", tmp_path, monkeypatch) == "deny"
    assert walks == []
