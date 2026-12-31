"""A Claude subagent running `coordinator-invoke` on a new-run fire op is denied; the EM's call is not."""

from __future__ import annotations

import pytest

from coordinator_core import deny_registry, machine_profile
from coordinator_core.bash_guards import deny_subagent_engine_fire as guard
from coordinator_core.session.engine_fire_caller import FIRE_OPS

_AGENT_ID = "a0123456789abcdef"


def _payload(command: str, agent_id: str | None = _AGENT_ID, tool: str = "Bash") -> dict:
    payload = {"tool_name": tool, "tool_input": {"command": command}, "cwd": ".", "session_id": "s-fire"}
    if agent_id is not None:
        payload["agent_id"] = agent_id
    return payload


def _denies(record) -> bool:
    return record is not None


@pytest.mark.parametrize("op", sorted(FIRE_OPS))
def test_subagent_fire_op_is_denied_naming_engine_fire_refused(op):
    record = guard.check(_payload(f"coordinator-invoke --repo . {op} '{{}}'"))
    assert _denies(record)
    assert "engine-fire-refused" in str(record)


@pytest.mark.parametrize("op", sorted(FIRE_OPS))
def test_the_same_command_without_agent_id_passes(op):
    assert guard.check(_payload(f"coordinator-invoke --repo . {op} '{{}}'", agent_id=None)) is None
    assert guard.check(_payload(f"coordinator-invoke {op} '{{}}'", agent_id="")) is None


@pytest.mark.parametrize(
    "command",
    [
        "coordinator-invoke dispatch.ask_gate '{}'",
        "coordinator-invoke review.roster '{}'",
        "grep -n dispatch.emit coordinator_core/ops/dispatch_emit/op.py",
        "echo workflow.fire",
        "coordinator-invoke plan.tasks.mutate '{}' <<'EOF'\nworkflow.fire\nEOF",
    ],
)
def test_in_run_ops_and_mentions_by_a_subagent_pass(command):
    assert guard.check(_payload(command)) is None


def test_launcher_forms_and_powershell_are_denied():
    assert _denies(guard.check(_payload("python coordinator/bin/coordinator-invoke.py dispatch.emit '{}'")))
    assert _denies(guard.check(_payload("& coordinator-invoke.ps1 workflow.fire '{}'", tool="PowerShell")))
    assert _denies(guard.check(_payload("cd x && coordinator-invoke.cmd engine_ask.submit '{}'")))


def test_malformed_payload_fails_open():
    assert guard.check({"tool_name": "Bash", "agent_id": _AGENT_ID, "tool_input": None}) is None
    assert guard.check({"tool_name": "Read", "agent_id": _AGENT_ID, "tool_input": {"command": "coordinator-invoke dispatch.emit"}}) is None


@pytest.mark.parametrize(
    "command",
    [
        "$L dispatch.emit '{}'",
        "eval \"$LAUNCH dispatch.emit '{}'\"",
        "echo dispatch.emit | xargs coordinator-invoke",
        "cmd=coordinator-; ${cmd}invoke dispatch.emit '{}'",
    ],
)
def test_documented_launcher_gaps_fail_open(command):
    assert guard.check(_payload(command)) is None


def test_the_deny_survives_apply_guard_level_for_a_subagent_caller():
    assert deny_registry.SUBAGENT_DENY_CLASS["deny-subagent-engine-fire"] == deny_registry.BOX_DEGRADING
    envelope = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "BLOCKED: engine-fire-refused: x",
        }
    }
    assert machine_profile.apply_guard_level("deny-subagent-engine-fire", envelope, subagent=True) is envelope
    clamped = machine_profile.apply_guard_level("deny-subagent-engine-fire", envelope)
    assert clamped["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_production_chain_denies_subagent_and_allows_em():
    import json

    from coordinator_core.bash_guards import dispatch

    cmd = "coordinator-invoke engine_ask.submit"
    denied = dispatch.evaluate_payload_json(json.dumps(_payload(cmd)))
    allowed = dispatch.evaluate_payload_json(json.dumps(_payload(cmd, agent_id=None)))
    assert "engine-fire-refused" in str(denied)
    assert "permissionDecision" in str(denied) and "'deny'" in str(denied)
    assert "engine-fire-refused" not in str(allowed)


def _warp_run(root, run_id, run=None):
    d = root / "state" / "warp" / run_id
    d.mkdir(parents=True)
    (d / "run.json").write_text(__import__("json").dumps(run or {}), encoding="utf-8")
    return d


def _chain_payload(root, params: dict, inline: bool = False) -> dict:
    import json as _json
    if inline:
        command = f"coordinator-invoke dispatch.emit '{_json.dumps(params)}'"
    else:
        (root / "p.json").write_text(_json.dumps(params), encoding="utf-8")
        command = "coordinator-invoke dispatch.emit --params-file p.json"
    payload = _payload(command)
    payload["cwd"] = str(root)
    return payload


_PARENT = "ask-20261215T133705-66581d"


@pytest.mark.parametrize("inline", [False, True])
def test_a_launcher_child_chain_emit_from_an_unchained_run_passes(tmp_path, inline):
    _warp_run(tmp_path, _PARENT)
    params = {"launcher_child": True, "chain_parent": _PARENT, "ask": True}
    assert guard.check(_chain_payload(tmp_path, params, inline)) is None


def test_a_chain_emit_whose_parent_already_has_a_child_is_denied(tmp_path):
    _warp_run(tmp_path, _PARENT)
    _warp_run(tmp_path, "warp-2026-12-15-child-20261215T140000-aaaaaa", {"chain_parent": _PARENT})
    params = {"launcher_child": True, "chain_parent": _PARENT}
    assert _denies(guard.check(_chain_payload(tmp_path, params)))


@pytest.mark.parametrize("params", [
    {"chain_parent": _PARENT},
    {"launcher_child": True},
    {"launcher_child": True, "chain_parent": "ask-20990101T000000-nosuch"},
    {"launcher_child": True, "chain_parent": "../escape"},
])
def test_an_emit_that_is_not_a_chain_hand_off_from_a_real_run_is_denied(tmp_path, params):
    _warp_run(tmp_path, _PARENT)
    assert _denies(guard.check(_chain_payload(tmp_path, params)))


def _research_emit_literals(script: str) -> list[str]:
    out = []
    start = script.find("{ from_sizing:")
    while start != -1:
        depth = 0
        for end in range(start, len(script)):
            depth += (script[end] == "{") - (script[end] == "}")
            if depth == 0:
                break
        out.append(script[start:end + 1])
        start = script.find("{ from_sizing:", end)
    return out


def _params_of(literal: str) -> dict:
    import re

    params = {k: True for k in re.findall(r"(\w+):", literal) if k not in ("cross_repo_approved",)}
    params["chain_parent"] = _PARENT
    params["launcher_child"] = "launcher_child: true" in literal
    return params


def test_every_research_chain_leg_emit_passes_the_guard_from_an_unchained_run(tmp_path):
    from coordinator_core.ops.dispatch_emit import ask_compose as ac

    _warp_run(tmp_path, _PARENT)
    kw = {"head": "H", "anchor": "A", "run_id": "r1"}
    scripts = {
        "in_run": ac._research_chain_js(**kw),
        "launcher_child": ac._research_chain_js(launcher_child=True, **kw),
        "split_leg": ac._research_split_chain_js(launcher_child=True, **kw),
        "pure_leg": ac._pure_research_chain_js(launcher_child=True, **kw),
    }
    for name, script in scripts.items():
        literals = _research_emit_literals(script)
        assert literals, name
        for literal in literals:
            assert guard.check(_chain_payload(tmp_path, _params_of(literal))) is None, (name, literal)


def _halted_child(tmp_path, name="warp-2026-12-15-child-20261215T140000-aaaaaa"):
    d = _warp_run(tmp_path, name, {"chain_parent": _PARENT})
    (d / "halted.json").write_text("{}", encoding="utf-8")
    (d / "run-stage.json").write_text('{"stage": "sizing"}', encoding="utf-8")


def test_a_chain_emit_whose_only_child_is_halted_passes_without_spawning(tmp_path, monkeypatch):
    import subprocess

    _warp_run(tmp_path, _PARENT)
    _halted_child(tmp_path)

    def _no_spawn(*a, **k):
        raise AssertionError("the guard spawned a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _no_spawn)
    monkeypatch.setattr(subprocess, "run", _no_spawn)
    params = {"launcher_child": True, "chain_parent": _PARENT}
    assert guard.check(_chain_payload(tmp_path, params)) is None


def test_a_chain_emit_whose_child_is_minted_only_is_still_denied(tmp_path):
    _warp_run(tmp_path, _PARENT)
    _warp_run(tmp_path, "warp-2026-12-15-child-20261215T140000-bbbbbb", {"chain_parent": _PARENT})
    params = {"launcher_child": True, "chain_parent": _PARENT}
    assert _denies(guard.check(_chain_payload(tmp_path, params)))


@pytest.mark.parametrize("params, needle", [
    ({"chain_parent": _PARENT}, "launcher_child"),
    ({"launcher_child": True}, "chain_parent"),
    ({"launcher_child": True, "chain_parent": "ask-20990101T000000-nosuch"}, "no record dir"),
])
def test_the_deny_text_names_the_failed_exemption_condition(tmp_path, params, needle):
    _warp_run(tmp_path, _PARENT)
    record = guard.check(_chain_payload(tmp_path, params))
    assert "Chain-emit exemption not met" in str(record) and needle in str(record)


def test_the_deny_text_names_the_pending_child(tmp_path):
    _warp_run(tmp_path, _PARENT)
    _warp_run(tmp_path, "warp-2026-12-15-child-20261215T140000-bbbbbb", {"chain_parent": _PARENT})
    record = guard.check(_chain_payload(tmp_path, {"launcher_child": True, "chain_parent": _PARENT}))
    assert "pending chained child warp-2026-12-15-child-20261215T140000-bbbbbb" in str(record)


_CHILD = "warp-2026-12-15-child-20261215T140000-cccccc"


@pytest.mark.parametrize("key", ["reserved_run_id", "resume_run_id"])
def test_a_launcher_child_emit_naming_its_existing_run_without_chain_parent_passes(tmp_path, key):
    _warp_run(tmp_path, _CHILD)
    assert guard.check(_chain_payload(tmp_path, {"launcher_child": True, key: _CHILD, "ask": True}, inline=True)) is None


@pytest.mark.parametrize("params", [
    {"launcher_child": True, "ask": True},
    {"launcher_child": True, "reserved_run_id": "warp-2099-01-01-nosuch-20990101T000000-ffffff"},
    {"launcher_child": True, "reserved_run_id": "../escape"},
    {"reserved_run_id": _CHILD},
])
def test_a_launcher_child_emit_without_chain_parent_or_a_real_run_is_still_denied(tmp_path, params):
    _warp_run(tmp_path, _CHILD)
    assert _denies(guard.check(_chain_payload(tmp_path, params, inline=True)))
