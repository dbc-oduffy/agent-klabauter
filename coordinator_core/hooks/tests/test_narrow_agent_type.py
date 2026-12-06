"""An all-tools dispatch (no type or general-purpose) draws a warn-only advisory naming a narrow type."""

from __future__ import annotations

import pytest

from coordinator_core import machine_profile
from coordinator_core.hooks import block_unenumerated_agent_type as roster_mod
from coordinator_core.hooks import guard_brief_prescribed_method as g
from coordinator_core.hooks.support import narrow_agent_type as nat


def _agent(**tool_input):
    return {"tool_name": "Agent", "tool_input": {"prompt": "x", **tool_input}}


def _workflow(script=None, **tool_input):
    if script is not None:
        tool_input["script"] = script
    return {"tool_name": "Workflow", "tool_input": tool_input}


def _hso(out):
    return out["hookSpecificOutput"]


def _assert_advisory(out):
    hso = _hso(out)
    assert "Explore" in hso["additionalContext"]
    assert "permissionDecision" not in hso and "updatedInput" not in hso
    return hso["additionalContext"]


@pytest.fixture
def roster(monkeypatch):
    names = frozenset({"Explore", "Plan", "general-purpose", "coordinator:executor", "coordinator:op-relay"})
    monkeypatch.setattr(roster_mod, "resolve_roster", lambda **kw: (names, None))
    return names


@pytest.mark.parametrize("tool_input", [{}, {"subagent_type": ""}, {"subagent_type": "  "}, {"subagent_type": "general-purpose"}])
def test_agent_all_tools_fires(tmp_path, roster, tool_input):
    _assert_advisory(g.evaluate(_agent(**tool_input), repo_root=tmp_path))


@pytest.mark.parametrize("name", ["Explore", "coordinator:executor", "fork", "workflow-subagent"])
def test_agent_narrow_type_is_a_control(tmp_path, roster, name):
    assert g.evaluate(_agent(subagent_type=name), repo_root=tmp_path) == {}


@pytest.mark.parametrize("script", [
    "agent(`p`)",
    "agent('p', {model: 'sonnet'})",
    "agent('p', {agentType: undefined})",
    "agent('p', {agentType: null, label: 'a'})",
    "agent('p', {agentType: 'general-purpose'})",
    "agent('p', {label: 'a', agentType: \"general-purpose\"})",
])
def test_workflow_all_tools_call_fires(tmp_path, roster, script):
    _assert_advisory(g.evaluate(_workflow(script), repo_root=tmp_path))


@pytest.mark.parametrize("script", [
    "agent('p', {agentType: 'Explore'})",
    "agent('p', {agentType: kind})",
    "agent('p', {agentType})",
    "agent('p', {...base})",
    "agent('p', opts)",
    "agent('p', {\"agentType\": 'Explore'})",
    "agent('p', {[key]: 'Explore'})",
    "// agent('p')\nconst s = \"agent('p')\"; agent('p', {agentType: 'Explore'})",
    "none('agent(')",
    "reagent(`p`)",
])
def test_workflow_uncertain_or_narrow_is_a_control(tmp_path, roster, script):
    assert g.evaluate(_workflow(script), repo_root=tmp_path) == {}


def test_workflow_counts_each_call(tmp_path, roster):
    script = "agent('a'); agent('b', {agentType: 'Explore'}); agent('c', {agentType: 'general-purpose'})"
    assert nat.untyped_agent_calls(script) == 2
    assert "2 all-tools dispatches" in _assert_advisory(g.evaluate(_workflow(script), repo_root=tmp_path))


def test_script_path_is_read_relative_to_cwd(tmp_path, roster):
    (tmp_path / "s.mjs").write_text("agent('p')", encoding="utf-8")
    payload = {**_workflow(scriptPath="s.mjs"), "cwd": str(tmp_path)}
    _assert_advisory(g.evaluate(payload))


def test_script_path_with_engine_receipt_is_skipped(tmp_path, roster):
    script = tmp_path / "s.mjs"
    script.write_text("agent('p')", encoding="utf-8")
    (tmp_path / "s.mjs.emitted.json").write_text("{}", encoding="utf-8")
    assert g.evaluate(_workflow(scriptPath=str(script)), repo_root=tmp_path) == {}


def test_unreadable_script_path_fails_open(tmp_path, roster):
    assert g.evaluate(_workflow(scriptPath=str(tmp_path / "absent.mjs")), repo_root=tmp_path) == {}


def test_script_read_is_capped(tmp_path, roster):
    script = tmp_path / "big.mjs"
    script.write_text(" " * 1_000_000 + "agent('p')", encoding="utf-8")
    assert g.evaluate(_workflow(scriptPath=str(script)), repo_root=tmp_path) == {}


def test_name_only_workflow_is_out_of_scope(tmp_path, roster):
    assert g.evaluate(_workflow(name="saved"), repo_root=tmp_path) == {}


def test_narrow_types_come_from_the_roster(roster):
    assert nat.narrow_types() == ["Explore", "coordinator:executor", "coordinator:op-relay"]


def test_narrow_types_list_only_what_the_box_has(monkeypatch):
    monkeypatch.setattr(roster_mod, "resolve_roster", lambda **kw: (frozenset({"Explore", "coordinator:executor"}), None))
    assert nat.narrow_types() == ["Explore", "coordinator:executor"]


@pytest.mark.parametrize("result", [(None, "no content root"), (frozenset(), None)])
def test_unresolved_roster_names_only_builtins(monkeypatch, tmp_path, result):
    monkeypatch.setattr(roster_mod, "resolve_roster", lambda **kw: result)
    ctx = _assert_advisory(g.evaluate(_agent(), repo_root=tmp_path))
    assert "Plan" in ctx and "coordinator:" not in ctx


def test_raising_roster_is_unresolved(monkeypatch):
    def boom(**kw):
        raise OSError("gone")

    monkeypatch.setattr(roster_mod, "resolve_roster", boom)
    assert nat.narrow_types() == ["Explore", "Plan"]


def test_message_is_one_line_naming_the_roles(tmp_path, roster):
    ctx = _hso(g.evaluate(_agent(), repo_root=tmp_path))["additionalContext"]
    assert "1 all-tools dispatch (no type or general-purpose)." in ctx
    assert "Explore (search), coordinator:executor (edits), coordinator:op-relay (one op)" in ctx
    assert "\n" not in ctx


def test_narrow_dispatch_reads_no_roster(tmp_path, monkeypatch):
    def boom(**kw):
        raise AssertionError("roster read for a narrow dispatch")

    monkeypatch.setattr(roster_mod, "resolve_roster", boom)
    assert g.evaluate(_agent(subagent_type="Explore"), repo_root=tmp_path) == {}
    assert g.evaluate(_workflow("agent('p', {agentType: 'Explore'})"), repo_root=tmp_path) == {}


@pytest.mark.parametrize("level", ["off", "warn", "strict"])
def test_never_a_deny_at_any_guard_level(tmp_path, roster, monkeypatch, level):
    monkeypatch.setattr(machine_profile, "guard_level", lambda name: level)
    for payload in (_agent(), _agent(subagent_type="general-purpose"), _workflow("agent('p')")):
        _assert_advisory(g.evaluate(payload, repo_root=tmp_path))


def test_fires_with_no_route_table(tmp_path, roster):
    assert not (tmp_path / ".claude").exists()
    _assert_advisory(g.evaluate(_agent(), repo_root=tmp_path))


def test_garbage_input_fails_open(roster):
    assert g.evaluate({"tool_name": "Agent", "tool_input": "x"}) == {}
    assert nat.untyped_agent_calls("agent(") == 0
    assert nat.untyped_agent_calls("") == 0


_LEAN = ("coordinator:lean-reader", "coordinator:lean-shell", "coordinator:lean-editor", "coordinator:lean-web")


@pytest.fixture
def lean_roster(monkeypatch):
    return _set_roster(monkeypatch, frozenset({"Explore", "general-purpose", *_LEAN}))


def _set_roster(monkeypatch, names):
    monkeypatch.setattr(roster_mod, "resolve_roster", lambda **kw: (names, None))
    return names


@pytest.mark.parametrize("prompt, target", [
    ("search the web for the latest pytest release notes", "coordinator:lean-web"),
    ("fetch https://example.com/doc and summarize", "coordinator:lean-web"),
    ("read src/a.py and explain it", "coordinator:lean-reader"),
    ("run pytest on the touched files", "coordinator:lean-shell"),
    ("edit foo.py to rename the helper", "coordinator:lean-editor"),
    ("x", "coordinator:lean-editor"),
    ("", "coordinator:lean-editor"),
])
@pytest.mark.parametrize("extra", [{}, {"subagent_type": "general-purpose"}, {"subagent_type": " "}])
def test_reroute_picks_the_lean_type_by_tool_need(lean_roster, prompt, target, extra):
    got = nat.reroute_target({"prompt": prompt, **extra})
    assert got is not None and got[0] == target
    assert got[1].startswith(f"general-purpose -> {target}")


def test_reroute_missing_prompt_defaults_to_editor(lean_roster):
    assert nat.reroute_target({})[0] == "coordinator:lean-editor"
    assert nat.reroute_target({"prompt": None})[0] == "coordinator:lean-editor"


@pytest.mark.parametrize("name", ["Explore", "coordinator:executor", "coordinator:lean-web"])
def test_reroute_leaves_a_narrow_type_alone(lean_roster, name):
    assert nat.reroute_target({"prompt": "edit foo.py", "subagent_type": name}) is None


def test_reroute_web_and_edit_maps_to_editor_and_names_dropped_web(lean_roster):
    target, note = nat.reroute_target({"prompt": "search the web then edit notes.md"})
    assert target == "coordinator:lean-editor"
    assert "web tools dropped" in note


def test_reroute_web_and_edit_prefers_web_editor_when_on_roster(monkeypatch):
    _set_roster(monkeypatch, frozenset({"general-purpose", "coordinator:lean-editor", "coordinator:lean-web-editor"}))
    target, note = nat.reroute_target({"prompt": "search the web then edit notes.md"})
    assert target == "coordinator:lean-web-editor"
    assert "dropped" not in note


@pytest.mark.parametrize("absent, prompt, target", [
    ("coordinator:lean-web", "search the web for x", "coordinator:lean-reader"),
    ("coordinator:lean-reader", "read a.py", "coordinator:lean-shell"),
    ("coordinator:lean-shell", "run the build", "coordinator:lean-editor"),
])
def test_reroute_absent_target_falls_to_the_next(monkeypatch, absent, prompt, target):
    _set_roster(monkeypatch, frozenset({"general-purpose", *_LEAN} - {absent}))
    assert nat.reroute_target({"prompt": prompt})[0] == target


@pytest.mark.parametrize("result", [(None, "no content root"), (frozenset({"Explore", "general-purpose"}), None)])
def test_reroute_with_no_lean_type_present_is_none(monkeypatch, result):
    monkeypatch.setattr(roster_mod, "resolve_roster", lambda **kw: result)
    assert nat.reroute_target({"prompt": "edit foo.py"}) is None


def test_reroute_raising_roster_is_none(monkeypatch):
    def boom(**kw):
        raise OSError("gone")

    monkeypatch.setattr(roster_mod, "resolve_roster", boom)
    assert nat.reroute_target({"prompt": "edit foo.py"}) is None


def test_reroute_garbage_input_is_none(lean_roster):
    assert nat.reroute_target("x") is None


def test_engine_op_door_carries_the_advisory(tmp_path, roster):
    _assert_advisory(g._handler(_agent(subagent_type="general-purpose"), repo_root=tmp_path))
