"""hooks.subagent_start_unreal_training_notice: declared-UE gate, one thin pointer line (addon path vs query), under the injector cap."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.hooks import subagent_start_unreal_training_notice as mod
from coordinator_core.hooks.tests import _doe_script_parity as parity
from coordinator_core.injector_budget import INJECTOR_CAP_BYTES

OP = "hooks.subagent_start_unreal_training_notice"
STAMP = "[coordinator] "


def _repo(tmp_path: Path, declaration: str | None) -> Path:
    (tmp_path / ".git").mkdir()
    if declaration is not None:
        (tmp_path / "coordinator.local.md").write_text(f"---\n{declaration}\n---\n", encoding="utf-8")
    return tmp_path


def _event(cwd: Path) -> dict:
    return {"hook_event_name": "SubagentStart", "agent_type": "coordinator:executor", "cwd": str(cwd)}


def _ctx(envelope: dict) -> str:
    return envelope["hookSpecificOutput"]["additionalContext"]


def test_declared_unreal_without_addon_emits_the_query_pointer(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "addon_path", lambda _name: "")
    env = parity.run_op(OP, _event(_repo(tmp_path, "project_type: unreal-engine")))
    assert env["hookSpecificOutput"]["hookEventName"] == "SubagentStart"
    assert _ctx(env) == STAMP + mod.QUERY_POINTER
    assert "permissionDecision" not in env["hookSpecificOutput"]


def test_declared_unreal_with_addon_emits_the_path_never_the_content(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "addon_path", lambda name: "/addon/ue-solution-agent.txt" if name == mod.AGENT_SOLUTION_FILE else "")
    env = parity.run_op(OP, _event(_repo(tmp_path, "project_type: unreal-engine")))
    assert "/addon/ue-solution-agent.txt" in _ctx(env)
    assert _ctx(env).count("\n") == 0


def test_over_cap_addon_path_falls_back_to_the_query_pointer(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "addon_path", lambda _name: "/" + "x" * INJECTOR_CAP_BYTES)
    env = parity.run_op(OP, _event(_repo(tmp_path, "project_type: unreal-engine")))
    assert _ctx(env) == STAMP + mod.QUERY_POINTER


@pytest.mark.parametrize("addon", ["", "/addon/ue-solution-agent.txt"])
def test_emitted_context_is_one_line_under_the_cap(tmp_path, monkeypatch, addon):
    monkeypatch.setattr(mod, "addon_path", lambda _name: addon)
    ctx = _ctx(parity.run_op(OP, _event(_repo(tmp_path, "project_type: unreal-engine"))))
    assert len(ctx[len(STAMP):].encode("utf-8")) <= INJECTOR_CAP_BYTES
    assert "\n" not in ctx


def test_subtype_declaration_counts_as_unreal(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "addon_path", lambda _name: "")
    decl = "project_type: game-dev\nproject_subtypes: [unreal]"
    assert _ctx(parity.run_op(OP, _event(_repo(tmp_path, decl)))) == STAMP + mod.QUERY_POINTER


@pytest.mark.parametrize("declaration", ["project_type: python-service", None])
def test_non_unreal_repo_is_silent(tmp_path, declaration):
    assert parity.run_op(OP, _event(_repo(tmp_path, declaration))) == {}


def test_malformed_payload_is_silent():
    assert parity.run_op(OP, {"hook_event_name": "SubagentStart", "cwd": 7}) == {}


def test_failure_in_the_notice_allows_and_stays_silent(tmp_path, monkeypatch):
    def boom(_cwd):
        raise RuntimeError("x")

    monkeypatch.setattr(mod, "notice", boom)
    assert parity.run_op(OP, _event(_repo(tmp_path, "project_type: unreal-engine"))) == {}


def test_addon_path_is_empty_when_the_addon_is_absent(monkeypatch):
    monkeypatch.setattr(mod, "ADDON_PACKAGE", "no_such_addon_package_xyz")
    assert mod.addon_path(mod.AGENT_SOLUTION_FILE) == ""
