
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.hooks import allow_emitted_workflow_fire as aewf
from coordinator_core.hooks import block_dispatch_suite_invocation as bdsi
from coordinator_core.hooks import block_workflow_foreign_emission as bwfe
from coordinator_core.hooks import block_workflow_unmodeled_agent as bwua
from coordinator_core.hooks import block_worktree_tool as bwt
from coordinator_core.hooks import nudge_multiwave_workflow as nmw
from coordinator_core.hooks import nudge_workflow_authoring_trampoline as nwat
from coordinator_core.hooks import strip_worktree_isolation as swi


@pytest.mark.parametrize(
    "op_name",
    [
        "hooks.block_workflow_foreign_emission",
        "hooks.block_workflow_unmodeled_agent",
        "hooks.allow_emitted_workflow_fire",
        "hooks.nudge_workflow_authoring_trampoline",
        "hooks.nudge_multiwave_workflow",
        "hooks.block_dispatch_suite_invocation",
        "hooks.strip_worktree_isolation",
        "hooks.block_worktree_tool",
    ],
)
def test_op_is_registered(op_name):
    assert op_name in ipc._REGISTRY


def test_bwfe_no_advisory_on_non_workflow(tmp_path):
    result = bwfe._handler({"tool_name": "Bash"})
    assert result == {}


def test_bwfe_sha_mismatch_denies_and_names_settings_home_launcher(tmp_path):
    script = tmp_path / "plan.workflow.mjs"
    script.write_text("console.log('a');\n", encoding="utf-8")
    receipt = script.with_name(script.name + ".emitted.json")
    receipt.write_text(
        json.dumps({"sha256": "0" * 64, "session_id": "abc12345"}),
        encoding="utf-8",
    )
    result = bwfe._handler(
        {
            "tool_name": "Workflow",
            "tool_input": {"scriptPath": str(script)},
            "cwd": str(tmp_path),
            "session_id": "abc12345",
        }
    )
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    reason = hso["permissionDecisionReason"]
    assert "changed after emission" in reason
    assert "--restamp" in reason
    assert "python3" not in reason


def test_bwfe_session_mismatch_denies(tmp_path):
    script = tmp_path / "plan.workflow.mjs"
    script.write_bytes(b"console.log('a');\n")
    actual_sha = hashlib.sha256(script.read_bytes()).hexdigest()
    receipt = script.with_name(script.name + ".emitted.json")
    receipt.write_text(
        json.dumps({"sha256": actual_sha, "session_id": "peer-session"}),
        encoding="utf-8",
    )
    result = bwfe._handler(
        {
            "tool_name": "Workflow",
            "tool_input": {"scriptPath": str(script)},
            "cwd": str(tmp_path),
            "session_id": "this-session",
        }
    )
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "DIFFERENT session" in hso["permissionDecisionReason"]


def test_bwfe_verifying_receipt_no_advisory(tmp_path):
    script = tmp_path / "plan.workflow.mjs"
    script.write_bytes(b"console.log('a');\n")
    actual_sha = hashlib.sha256(script.read_bytes()).hexdigest()
    receipt = script.with_name(script.name + ".emitted.json")
    receipt.write_text(
        json.dumps({"sha256": actual_sha, "session_id": "same"}), encoding="utf-8"
    )
    result = bwfe._handler(
        {
            "tool_name": "Workflow",
            "tool_input": {"scriptPath": str(script)},
            "cwd": str(tmp_path),
            "session_id": "same",
        }
    )
    assert result == {}


def test_bwfe_no_receipt_no_advisory(tmp_path):
    script = tmp_path / "hand-authored.workflow.mjs"
    script.write_text("console.log('a');\n", encoding="utf-8")
    result = bwfe._handler(
        {
            "tool_name": "Workflow",
            "tool_input": {"scriptPath": str(script)},
            "cwd": str(tmp_path),
        }
    )
    assert result == {}


def test_bwfe_sha_mismatch_denies_through_the_wrapped_envelope(tmp_path):
    script = tmp_path / "plan.workflow.mjs"
    script.write_text("console.log('a');\n", encoding="utf-8")
    receipt = script.with_name(script.name + ".emitted.json")
    receipt.write_text(
        json.dumps({"sha256": "0" * 64, "session_id": "abc12345"}),
        encoding="utf-8",
    )
    result = bwfe._handler(
        {
            "payload": {
                "tool_name": "Workflow",
                "tool_input": {"scriptPath": str(script)},
                "cwd": str(tmp_path),
                "session_id": "abc12345",
            }
        }
    )
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"


def test_aewf_never_denies(tmp_path):
    for payload in (
        {},
        {"tool_name": "Workflow", "tool_input": {}},
        {"tool_name": "Workflow", "tool_input": {"script": "console.log(1)"}},
        {"tool_name": "Workflow", "tool_input": {"scriptPath": "/nope/nope.mjs"}},
    ):
        result = aewf._handler(payload)
        if result:
            decision = result.get("hookSpecificOutput", {}).get("permissionDecision")
            assert decision != "deny"


def test_aewf_allows_on_verifying_receipt(tmp_path):
    script = tmp_path / "plan.workflow.mjs"
    script.write_bytes(b"console.log('a');\n")
    actual_sha = hashlib.sha256(script.read_bytes()).hexdigest()
    receipt = script.with_name(script.name + ".emitted.json")
    receipt.write_text(
        json.dumps({"sha256": actual_sha, "session_id": "s1", "plan": "my-plan.md"}),
        encoding="utf-8",
    )
    result = aewf._handler(
        {
            "tool_name": "Workflow",
            "tool_input": {"scriptPath": str(script)},
            "cwd": str(tmp_path),
            "session_id": "s1",
        }
    )
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "my-plan.md" in hso["additionalContext"]


def test_aewf_warns_without_a_decision_for_inline_script():
    result = aewf._handler(
        {"tool_name": "Workflow", "tool_input": {"script": "console.log(1)"}}
    )
    hso = result["hookSpecificOutput"]
    assert "permissionDecision" not in hso
    assert aewf.HAND_ROLLED_WARNING in hso["additionalContext"]


@pytest.mark.parametrize("replacement", [b"agent({prompt: 'different'});", None])
def test_receipt_guards_use_same_snapshot_through_inline_rewrite(tmp_path, replacement):
    script = tmp_path / "plan.workflow.mjs"
    original = b"agent({agentType: 'coordinator:plan-author'});\r\n"
    script.write_bytes(original)
    receipt = script.with_name(script.name + ".emitted.json")
    receipt.write_text(json.dumps({
        "sha256": hashlib.sha256(original).hexdigest(), "session_id": "same", "plan": "plan.md",
    }), encoding="utf-8")
    snapshot = aewf.ReceiptScriptSnapshot(script, script.read_bytes())
    payload = {
        "tool_name": "Workflow", "tool_input": {"scriptPath": str(script)},
        "session_id": "same", aewf.RECEIPT_SCRIPT_SNAPSHOT_KEY: snapshot,
    }
    assert bwfe._handler(payload) == {}

    if replacement is None:
        script.unlink()
    else:
        script.write_bytes(replacement)
    assert bwfe._handler(payload) == {}

    # The tier hook's bound inline rewrite removes the path from tool_input.
    payload["tool_input"] = {"script": original.decode("utf-8")}
    hso = aewf._handler(payload)["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "plan.md" in hso["additionalContext"]


@pytest.mark.parametrize("mismatch", ["sha256", "session_id"])
def test_snapshot_preserves_receipt_refusal(tmp_path, mismatch):
    script = tmp_path / "plan.workflow.mjs"
    original = b"agent({agentType: 'coordinator:plan-author'});"
    replacement = b"console.log('replacement');"
    script.write_bytes(original)
    snapshot = aewf.ReceiptScriptSnapshot(script, script.read_bytes())
    script.write_bytes(replacement)
    receipt = {"sha256": hashlib.sha256(original).hexdigest(), "session_id": "same"}
    receipt[mismatch] = (hashlib.sha256(replacement).hexdigest() if mismatch == "sha256" else "peer")
    script.with_name(script.name + ".emitted.json").write_text(json.dumps(receipt), encoding="utf-8")
    payload = {
        "tool_name": "Workflow", "tool_input": {"scriptPath": str(script)},
        "session_id": "same", aewf.RECEIPT_SCRIPT_SNAPSHOT_KEY: snapshot,
    }
    hso = bwfe._handler(payload)["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    reason = "changed after emission" if mismatch == "sha256" else "DIFFERENT session"
    assert reason in hso["permissionDecisionReason"]
    assert aewf._handler(payload) == {}


def test_snapshot_without_receipt_preserves_foreign_guard_policy(tmp_path):
    script = tmp_path / "plan.workflow.mjs"
    original = b"agent({prompt: 'write work'});"
    snapshot = aewf.ReceiptScriptSnapshot(script, original)
    script.write_bytes(b"agent({agentType: 'Explore'});")
    payload = {
        "tool_name": "Workflow", "tool_input": {"scriptPath": str(script)},
        aewf.RECEIPT_SCRIPT_SNAPSHOT_KEY: snapshot,
    }
    assert bwfe._handler(payload)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "permissionDecision" not in aewf._handler(payload)["hookSpecificOutput"]
    del payload[aewf.RECEIPT_SCRIPT_SNAPSHOT_KEY]
    assert bwfe._handler(payload) == {}


def test_serialized_snapshot_cannot_supply_receipt_authority(tmp_path):
    from coordinator_core.hooks import preuse_workflow_dispatch as chain

    script = tmp_path / "plan.workflow.mjs"
    original = "agent({agentType: 'coordinator:plan-author'});"
    script.write_text("console.log('changed');", encoding="utf-8")
    sha = hashlib.sha256(original.encode()).hexdigest()
    script.with_name(script.name + ".emitted.json").write_text(
        json.dumps({"sha256": sha}), encoding="utf-8")
    payload = {
        "tool_name": "Workflow", "tool_input": {"scriptPath": str(script)},
        aewf.RECEIPT_SCRIPT_SNAPSHOT_KEY: {"path": str(script), "content": original, "sha256": sha},
    }
    assert bwfe._handler(payload)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert aewf._handler(payload) == {}
    assert chain._handler(payload, tmp_path)["hookSpecificOutput"]["permissionDecision"] == "deny"
    payload["tool_input"]["script"] = original
    assert chain._handler(payload, tmp_path)["hookSpecificOutput"]["permissionDecision"] == "deny"
    payload["tool_input"] = {"script": original}
    assert bwfe._handler(payload)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "permissionDecision" not in aewf._handler(payload)["hookSpecificOutput"]


def test_swi_strips_worktree_isolation():
    result = swi._handler(
        {
            "tool_name": "Workflow",
            "tool_input": {"scriptPath": "x.mjs", "isolation": "worktree"},
        }
    )
    hso = result["hookSpecificOutput"]
    assert hso["updatedInput"] == {"scriptPath": "x.mjs"}
    assert "isolation" not in hso["updatedInput"]
    assert "worktree" in hso["additionalContext"].lower()


def test_swi_passes_through_other_isolation_values():
    result = swi._handler(
        {"tool_name": "Workflow", "tool_input": {"isolation": "remote"}}
    )
    assert result == {}


def test_swi_no_advisory_on_non_workflow():
    result = swi._handler(
        {"tool_name": "Agent", "tool_input": {"isolation": "worktree"}}
    )
    assert result == {}


def test_bwt_denies_enter_worktree():
    result = bwt._handler({"tool_name": "EnterWorktree"})
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "Worktrees banned" in hso["permissionDecisionReason"]


def test_bwt_denies_with_a_marker_file_at_the_root(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (tmp_path / ".coordinator-override-worktree-guard").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    result = bwt._handler({"tool_name": "EnterWorktree"})
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_bwt_allows_exit_worktree():
    result = bwt._handler({"tool_name": "ExitWorktree"})
    assert result == {}


def test_bwt_no_advisory_on_other_tool():
    result = bwt._handler({"tool_name": "Bash"})
    assert result == {}


def test_bwt_denies_enter_worktree_through_the_wrapped_envelope():
    result = bwt._handler({"payload": {"tool_name": "EnterWorktree"}})
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"


def test_nwat_no_advisory_without_real_session(tmp_path):
    result = nwat._handler(
        {
            "tool_name": "Skill",
            "tool_input": {"skill": "workflow-authoring"},
            "session_id": "not-a-uuid",
        }
    )
    assert result == {}


def test_nwat_no_advisory_for_scriptpath_launch():
    result = nwat._handler(
        {
            "tool_name": "Workflow",
            "tool_input": {"scriptPath": "x.mjs"},
            "session_id": "11111111-1111-4111-8111-111111111111",
        }
    )
    assert result == {}


def test_nwat_no_advisory_for_other_skill():
    result = nwat._handler(
        {
            "tool_name": "Skill",
            "tool_input": {"skill": "unrelated-skill"},
            "session_id": "11111111-1111-4111-8111-111111111111",
        }
    )
    assert result == {}


def test_nmw_no_advisory_on_subagent_dispatch():
    result = nmw._handler(
        {
            "tool_name": "Agent",
            "agent_id": "some-agent",
            "tool_input": {"subagent_type": "coordinator:executor"},
            "session_id": "11111111-1111-4111-8111-111111111111",
        }
    )
    assert result == {}


def test_nmw_no_advisory_for_non_write_capable_type():
    result = nmw._handler(
        {
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "Explore"},
            "session_id": "11111111-1111-4111-8111-111111111111",
        }
    )
    assert result == {}


def test_nmw_env_override_suppresses():
    result = nmw._handler(
        {
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "coordinator:executor"},
            "session_id": "11111111-1111-4111-8111-111111111111",
            "env": {"COORDINATOR_OVERRIDE_MULTIWAVE_WORKFLOW": "1"},
        }
    )
    assert result == {}


def test_bdsi_no_advisory_on_non_dispatch_tool():
    result = bdsi._handler({"tool_name": "Bash"})
    assert result == {}


_BDSI_FIRING_PROMPT = "Run the full test suite: python3 -m pytest"


def test_bdsi_denies_imperative_suite_command():
    result = bdsi._handler(
        {"tool_name": "Agent", "tool_input": {"prompt": _BDSI_FIRING_PROMPT}}
    )
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "Tier-" in hso["permissionDecisionReason"]


def test_bdsi_override_marker_suppresses():
    result = bdsi._handler(
        {
            "tool_name": "Agent",
            "tool_input": {
                "prompt": (
                    "COORDINATOR-OVERRIDE-DISPATCH-SUITE-GUARD: verifying breadth\n"
                    + _BDSI_FIRING_PROMPT
                )
            },
        }
    )
    assert result == {}


def test_bdsi_env_override_suppresses():
    result = bdsi._handler(
        {
            "tool_name": "Agent",
            "tool_input": {"prompt": _BDSI_FIRING_PROMPT},
            "env": {"COORDINATOR_OVERRIDE_DISPATCH_SUITE_GUARD": "1"},
        }
    )
    assert result == {}


def test_bdsi_denies_imperative_suite_command_through_the_wrapped_envelope():
    result = bdsi._handler(
        {"payload": {"tool_name": "Agent", "tool_input": {"prompt": _BDSI_FIRING_PROMPT}}}
    )
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"


def test_bwua_pins_unmodeled_agent_without_a_transcript():
    result = bwua._handler(
        {"tool_name": "Workflow", "tool_input": {"script": "agent('do the thing')"}}
    )
    hso = result["hookSpecificOutput"]
    assert "permissionDecision" not in hso
    assert "agent('do the thing', __agentTier({}))" in hso["updatedInput"]["script"]
    assert "additionalContext" not in hso


def test_bwua_passed_model_is_still_routed_through_the_tier_function():
    script = "agent('a', {model: 'sonnet'}); agent('b');"
    hso = bwua._handler(
        {"tool_name": "Workflow", "tool_input": {"script": script}}
    )["hookSpecificOutput"]
    assert hso["updatedInput"]["script"].startswith(
        "agent('a', __agentTier({model: 'sonnet'})); agent('b', __agentTier({}));"
    )
    assert "additionalContext" not in hso


@pytest.mark.parametrize("compact", [False, True])
def test_bwua_already_pinned_script_is_left_alone(tmp_path, monkeypatch, compact):
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "repo-scout.md").write_text("---\nname: repo-scout\nmodel: haiku\n---\nbody\n", encoding="utf-8")
    monkeypatch.setattr(bwua, "_agents_dir", lambda: agents)
    table = bwua.agent_tier_table()
    script, *_ = bwua._pin_agent_tiers("agent('b', {agentType: 'coordinator:repo-scout'});", table, compact_table=compact)
    entry = '"coordinator:repo-scout": {"model": "haiku", "tier": 1}'
    assert (entry.replace(" ", "") if compact else entry) in script
    assert bwua._handler({"tool_name": "Workflow", "tool_input": {"script": script}}) == {}


def test_bwua_pm_key_forces_one_model_over_an_emitted_table():
    emitted, _ = bwua.pin_agent_tiers("agent('x', {model: 'opus'})", {"coordinator:staff-eng": {"tier": 3, "model": "opus"}})
    hso = bwua._handler(
        {
            "tool_name": "Workflow",
            "tool_input": {"script": emitted},
            "env": {"COORDINATOR_OVERRIDE_WORKFLOW_MODEL_GUARD": "haiku"},
        }
    )["hookSpecificOutput"]
    script = hso["updatedInput"]["script"]
    assert script.count("function __agentTier(") == 1
    assert "model:'haiku'" in script and "staff-eng" not in script
    assert "additionalContext" not in hso


def test_bwua_pm_key_ignores_a_non_model_value():
    script = "agent('x')"
    plain = bwua._handler({"tool_name": "Workflow", "tool_input": {"script": script}})
    keyed = bwua._handler(
        {
            "tool_name": "Workflow",
            "tool_input": {"script": script},
            "env": {"COORDINATOR_OVERRIDE_WORKFLOW_MODEL_GUARD": "1"},
        }
    )
    assert keyed == plain


def test_bwua_count_agent_modeled_matches_ground_truth():
    script = (
        "// this script's twin, don't crash\n"
        "agent('first', {model: 'sonnet'});\n"
        "agent('second');\n"
    )
    stripped = bwua._strip_comments(script)
    agent_n, modeled_n, _ = bwua._count_agent_modeled_with_types(stripped)
    assert agent_n == 2
    assert modeled_n == 1
