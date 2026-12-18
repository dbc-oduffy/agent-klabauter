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
    assert ed.ops_for("PreToolUse", "Bash") == ("hooks.preuse_bash_dispatch", "hooks.em_submit_injection")
    assert ed.ops_for("PreToolUse", "PowerShell") == ("hooks.preuse_bash_dispatch",)  # no em_submit_injection
    assert ed.ops_for("PreToolUse", "BashX") == ()
    assert ed.ops_for("PreToolUse", "Skill") == ("hooks.preuse_skill_dispatch",)
    assert ed.ops_for("Stop", None) == ("hooks.stop_dispatch",)
    assert ed.ops_for("Stop", "anything") == ("hooks.stop_dispatch",)
    assert ed.ops_for("SessionStart", "Bash") == ()


def test_post_agent_runs_ordered_legs_once():
    ops = ed.ops_for("PostToolUse", "Agent")
    assert ops == ("hooks.postuse_advisory_dispatch", "hooks.agent_postuse_dispatch")
    assert len(ops) == len(set(ops))


def test_merge_first_deny_wins_and_short_circuits():
    first = env.deny("PreToolUse", "first")
    second = env.deny("PreToolUse", "second")
    advisory = env.context_only("PreToolUse", "note")
    assert ed.merge_envelopes("PreToolUse", [advisory, first, second]) is first


def test_merge_stop_block_is_a_deny():
    block = env.deny("Stop", "held")
    assert ed.merge_envelopes("Stop", [env.event_advisory("Stop", "fyi"), block]) is block


def test_merge_concatenates_advisories_in_order_with_one_stamp():
    merged = ed.merge_envelopes(
        "PostToolUse",
        [env.post_advisory("alpha"), {}, env.post_advisory("beta"), None],
    )
    text = merged["hookSpecificOutput"]["additionalContext"]
    assert text == "[coordinator] alpha\n\nbeta"
    assert merged["hookSpecificOutput"]["hookEventName"] == "PostToolUse"


def test_merge_stop_advisory_is_system_message_only():
    merged = ed.merge_envelopes("Stop", [env.event_advisory("Stop", "a"), env.event_advisory("Stop", "b")])
    assert merged == {"systemMessage": "[coordinator] a\n\nb"}


def test_merge_keeps_first_rewrite_and_folds_advisory_text():
    merged = ed.merge_envelopes(
        "PreToolUse",
        [
            env.context_only("PreToolUse", "note"),
            env.rewrite_input("PreToolUse", {"command": "one"}, "why one"),
            env.rewrite_input("PreToolUse", {"command": "two"}),
        ],
    )
    hso = merged["hookSpecificOutput"]
    assert hso["updatedInput"] == {"command": "one"}
    assert hso["additionalContext"] == "[coordinator] note\n\nwhy one"


def test_merge_nothing_is_no_advisory():
    assert ed.merge_envelopes("PreToolUse", []) == {}
    assert ed.merge_envelopes("PreToolUse", [{}, None, "x"]) == {}
