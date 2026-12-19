"""Pins the hooks.dispatch_event contract: table shape, matcher resolution, merge rule."""

from __future__ import annotations

import re

from coordinator_core import _hook_envelope as env
from coordinator_core.hooks import event_dispatch as ed
from coordinator_core.ops._registry_map import OP_MODULE_MAP


def _stub_ops(monkeypatch, table):
    """Route `get_op_handler` to in-test handlers keyed by op name."""
    from coordinator_core import ipc

    monkeypatch.setattr(ipc, "get_op_handler", lambda name, msg=None: table.get(name))


def test_dispatch_event_unmatched_event_answers_no_advisory():
    assert ed.dispatch_event({"hook_event_name": "SessionStart", "tool_name": "Bash"}) == {}
    assert ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Nope"}) == {}


def test_dispatch_event_returns_a_table_op_deny(monkeypatch):
    deny = env.deny("PreToolUse", "no")
    _stub_ops(monkeypatch, {"hooks.preuse_bash_dispatch": lambda e: deny, "hooks.em_submit_injection": lambda e: {}})
    assert ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"}) == deny


def test_dispatch_event_allows_when_no_op_denies(monkeypatch):
    _stub_ops(
        monkeypatch,
        {
            "hooks.preuse_bash_dispatch": lambda e: {},
            "hooks.em_submit_injection": lambda e: env.context_only("PreToolUse", "hint"),
        },
    )
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"})
    assert out["hookSpecificOutput"]["additionalContext"] == "[coordinator] hint"


def test_dispatch_event_stops_at_first_deny_and_skips_later_ops(monkeypatch):
    ran = []
    deny = env.deny("PreToolUse", "first")

    def op(name, out):
        def _h(e):
            ran.append(name)
            return out

        return _h

    _stub_ops(
        monkeypatch,
        {
            "hooks.guard_brief_prescribed_method": op("a", deny),
            "hooks.nudge_em_agent_dispatch": op("b", {}),
            "hooks.preuse_agent_dispatch": op("c", {}),
        },
    )
    assert ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Agent"}) == deny
    assert ran == ["a"]


def test_dispatch_event_raising_op_is_skipped_fail_open(monkeypatch):
    def boom(e):
        raise RuntimeError("x")

    _stub_ops(
        monkeypatch,
        {
            "hooks.preuse_bash_dispatch": boom,
            "hooks.em_submit_injection": lambda e: env.context_only("PreToolUse", "kept"),
        },
    )
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"})
    assert out["hookSpecificOutput"]["additionalContext"] == "[coordinator] kept"


def test_dispatch_event_holds_a_deny_in_the_outer_slot(monkeypatch):
    from coordinator_core.hooks import _preuse_phases as pp

    deny = env.deny("PreToolUse", "held")
    seen = []
    real = pp.hold_verdict
    monkeypatch.setattr(pp, "hold_verdict", lambda out: (seen.append(out), real(out)))
    _stub_ops(monkeypatch, {"hooks.preuse_bash_dispatch": lambda e: deny})
    assert ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"}) == deny
    assert seen == [deny]


def test_dispatch_event_deadline_between_ops_answers_no_advisory_when_nothing_held(monkeypatch):
    from coordinator_core.hooks import _preuse_phases as pp

    deny = env.deny("PreToolUse", "held")
    calls = []

    def fake_check(phase):
        calls.append(phase)
        if len(calls) == 2:
            raise pp.DeadlineStop(phase)

    monkeypatch.setattr(pp, "check_deadline", fake_check)
    # First op answers an advisory then the deadline trips before op two; nothing was held -> {}.
    _stub_ops(
        monkeypatch,
        {
            "hooks.preuse_bash_dispatch": lambda e: env.context_only("PreToolUse", "a"),
            "hooks.em_submit_injection": lambda e: deny,
        },
    )
    assert ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"}) == {}


def test_workflow_row_resolves_in_manifest_order():
    assert ed.ops_for("PreToolUse", "Workflow") == (
        "hooks.guard_brief_prescribed_method",
        "hooks.nudge_em_agent_dispatch",
        "hooks.em_submit_injection",
        "hooks.preuse_workflow_dispatch",
    )
    assert ed.ops_for("PreToolUse", "Agent") == (
        "hooks.guard_brief_prescribed_method",
        "hooks.nudge_em_agent_dispatch",
        "hooks.preuse_agent_dispatch",
    )
    assert ed.ops_for("PreToolUse", "Monitor") == ("hooks.preuse_monitor_dispatch",)


def test_table_shape_and_ops_are_registered():
    assert ed.EVENT_TABLE
    for row in ed.EVENT_TABLE:
        assert row.event in {"PreToolUse", "PostToolUse", "Stop"}
        re.compile(row.matcher)
        assert row.ops and all(op in OP_MODULE_MAP for op in row.ops)
        assert row.leg_class in {ed.BLOCKING, ed.RECONSTRUCTABLE}
        # An advisory row can never deny, so it cannot carry a blocking leg.
        assert not (row.advisory and row.leg_class == ed.BLOCKING)


def test_every_per_family_aggregator_is_seeded():
    seeded = {op for row in ed.EVENT_TABLE for op in row.ops}
    assert {
        "hooks.preuse_skill_dispatch",
        "hooks.agent_postuse_dispatch",
        "hooks.postuse_advisory_dispatch",
    } <= seeded


def test_matcher_resolution_is_a_full_match_and_empty_matches_all():
    assert ed.ops_for("PreToolUse", "Bash") == (
        "hooks.preuse_bash_dispatch",
        "hooks.em_submit_injection",
        "hooks.preuse_bash_bulk_cpu_priority",
    )
    assert ed.ops_for("PreToolUse", "PowerShell") == (  # no em_submit_injection
        "hooks.preuse_bash_dispatch",
        "hooks.preuse_bash_bulk_cpu_priority",
    )
    assert ed.ops_for("PreToolUse", "BashX") == ()
    assert ed.ops_for("PreToolUse", "Skill") == ("hooks.preuse_skill_dispatch",)
    assert ed.ops_for("Stop", None) == ("hooks.stop_dispatch",)
    assert ed.ops_for("Stop", "anything") == ("hooks.stop_dispatch",)
    assert ed.ops_for("SessionStart", "Bash") == ()


def test_post_agent_runs_ordered_legs_once():
    ops = ed.ops_for("PostToolUse", "Agent")
    assert ops == ("hooks.agent_postuse_dispatch", "hooks.postuse_advisory_dispatch")
    assert len(ops) == len(set(ops))


def test_merge_first_deny_wins_and_short_circuits():
    first = env.deny("PreToolUse", "first")
    second = env.deny("PreToolUse", "second")
    assert ed.merge_envelopes("PreToolUse", [first, second]) is first


def test_merge_deny_keeps_earlier_contexts_and_rewrite():
    deny = env.deny("PreToolUse", "no")
    merged = ed.merge_envelopes(
        "PreToolUse",
        [
            env.context_only("PreToolUse", "note"),
            env.rewrite_input("PreToolUse", {"command": "one"}),
            deny,
            env.context_only("PreToolUse", "never"),
        ],
    )
    hso = merged["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert hso["permissionDecisionReason"] == deny["hookSpecificOutput"]["permissionDecisionReason"]
    assert hso["additionalContext"] == "[coordinator] note"
    assert hso["updatedInput"] == {"command": "one"}


def test_merge_stop_block_is_a_deny():
    block = env.deny("Stop", "held")
    assert ed.merge_envelopes("Stop", [block]) is block
    merged = ed.merge_envelopes("Stop", [env.event_advisory("Stop", "fyi"), block])
    assert merged == {"decision": "block", "reason": "[coordinator] held", "systemMessage": "[coordinator] fyi"}


def test_merge_concatenates_advisories_in_order_with_one_stamp():
    merged = ed.merge_envelopes(
        "PostToolUse",
        [env.post_advisory("alpha"), {}, env.post_advisory("beta"), None],
    )
    text = merged["hookSpecificOutput"]["additionalContext"]
    assert text == "[coordinator] alpha\n[coordinator] beta"
    assert merged["hookSpecificOutput"]["hookEventName"] == "PostToolUse"


def test_merge_stop_advisory_is_system_message_only():
    merged = ed.merge_envelopes("Stop", [env.event_advisory("Stop", "a"), env.event_advisory("Stop", "b")])
    assert merged == {"systemMessage": "[coordinator] a\n[coordinator] b"}


def test_merge_last_rewrite_wins_and_text_keeps_own_stamps():
    merged = ed.merge_envelopes(
        "PreToolUse",
        [
            env.context_only("PreToolUse", "note"),
            env.rewrite_input("PreToolUse", {"command": "one"}, "why one"),
            env.rewrite_input("PreToolUse", {"command": "two"}),
        ],
    )
    hso = merged["hookSpecificOutput"]
    assert hso["updatedInput"] == {"command": "two"}
    assert hso["additionalContext"] == "[coordinator] note\n[coordinator] why one"


def test_merge_nothing_is_no_advisory():
    assert ed.merge_envelopes("PreToolUse", []) == {}
    assert ed.merge_envelopes("PreToolUse", [{}, None, "x"]) == {}


def test_merge_keeps_system_message_top_level_with_no_guard_level_or_allow():
    merged = ed.merge_envelopes(
        "PreToolUse",
        [{"systemMessage": "a"}, env.context_only("PreToolUse", "ctx"), {"systemMessage": "b"}],
    )
    assert merged["systemMessage"] == "a\nb"
    assert merged["hookSpecificOutput"]["additionalContext"] == "[coordinator] ctx"
    assert "guardLevel" not in merged and "permissionDecision" not in merged["hookSpecificOutput"]


def test_new_rows_resolve_in_manifest_order():
    assert ed.ops_for("PreToolUse", "SendMessage") == (
        "hooks.preuse_sendmessage_dispatch",
        "hooks.block_group_em_agent_cap_grant",
        "hooks.rewrite_sendmessage_peer_name",
    )
    assert ed.ops_for("PreToolUse", "AskUserQuestion") == ("hooks.nudge_autonomous_askuserquestion",)
    assert ed.ops_for("PostToolUse", "Write") == (
        "hooks.postuse_stop_family_dispatch",
        "hooks.postuse_advisory_dispatch",
    )
    for tool in ("Bash", "PowerShell"):
        assert ed.ops_for("PreToolUse", tool)[-1] == "hooks.preuse_bash_bulk_cpu_priority"
    for op in (
        "hooks.block_group_em_agent_cap_grant",
        "hooks.rewrite_sendmessage_peer_name",
        "hooks.nudge_autonomous_askuserquestion",
        "hooks.preuse_bash_bulk_cpu_priority",
    ):
        (row,) = [r for r in ed.EVENT_TABLE if op in r.ops]
        assert row.advisory and row.leg_class == ed.RECONSTRUCTABLE


def test_later_op_sees_earlier_rewritten_tool_input_without_mutating_event(monkeypatch):
    seen = []
    original = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "a"}}

    def second(e):
        seen.append(e["tool_input"])
        return env.context_only("PreToolUse", "two")

    _stub_ops(
        monkeypatch,
        {
            "hooks.preuse_bash_dispatch": lambda e: env.rewrite_input("PreToolUse", {"command": "b"}),
            "hooks.em_submit_injection": second,
            "hooks.preuse_bash_bulk_cpu_priority": lambda e: {},
        },
    )
    out = ed.dispatch_event(original)
    assert seen == [{"command": "b"}]
    assert original["tool_input"] == {"command": "a"}
    assert out["hookSpecificOutput"]["updatedInput"] == {"command": "b"}


def test_op_answer_is_shaped_before_merging(monkeypatch):
    explicit_allow = {
        "guardLevel": "x",
        "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"},
    }
    _stub_ops(
        monkeypatch,
        {
            "hooks.block_group_em_agent_cap_grant": lambda e: explicit_allow,
            "hooks.preuse_sendmessage_dispatch": lambda e: None,
            "hooks.rewrite_sendmessage_peer_name": lambda e: "garbage",
        },
    )
    assert ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "SendMessage"}) == {}


def test_deny_after_advisory_keeps_context_through_dispatch(monkeypatch):
    _stub_ops(
        monkeypatch,
        {
            "hooks.preuse_sendmessage_dispatch": lambda e: env.context_only("PreToolUse", "note"),
            "hooks.block_group_em_agent_cap_grant": lambda e: env.deny("PreToolUse", "no"),
            "hooks.rewrite_sendmessage_peer_name": lambda e: env.context_only("PreToolUse", "never"),
        },
    )
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "SendMessage"})
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert hso["additionalContext"] == "[coordinator] note"
