"""Pins the hooks.dispatch_event contract: table shape, matcher resolution, merge rule."""

from __future__ import annotations

import re
import subprocess
import threading
import time
import uuid

import pytest

from coordinator_core import _hook_envelope as env
from coordinator_core.hooks import event_dispatch as ed
from coordinator_core.ops._registry_map import OP_MODULE_MAP

_SPAWN = "hooks.plugin_leg_guard_runaway_spawn"
_FAMILY = "hooks.plugin_leg_guard_family_stage_prompt_preamble"
_WRITE = "hooks.plugin_leg_preuse_write_dispatch"
_CONFIG = "hooks.plugin_leg_pretooluse_config_abs_path_guard"
_SYNTAX = "hooks.plugin_leg_guard_python_syntax_on_write"
_ROUTE = "hooks.plugin_leg_postuse_sendmessage_unimatrix_route"
_README = "hooks.plugin_leg_postuse_split_readme_autosync"


def _stub_ops(monkeypatch, table):
    """Route `get_op_handler` to in-test handlers keyed by op name; an op not named answers nothing."""
    from coordinator_core import ipc

    def handler_for(name, msg=None):
        stub = table.get(name, lambda e: {})
        return lambda event, repo_root=None: stub(event)

    monkeypatch.setattr(ipc, "get_op_handler", handler_for)


def test_dispatch_event_unmatched_event_answers_no_advisory():
    assert ed.dispatch_event({"hook_event_name": "NoSuchEvent", "tool_name": "Bash"}) == {}
    assert ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Nope"}) == {}


def test_dispatch_event_returns_a_table_op_deny(monkeypatch):
    deny = env.deny("PreToolUse", "no")
    _stub_ops(monkeypatch, {"hooks.preuse_bash_dispatch": lambda e: deny, "hooks.em_presubmit_advisory": lambda e: {}})
    assert ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"}) == deny


def test_dispatch_event_allows_when_no_op_denies(monkeypatch):
    _stub_ops(
        monkeypatch,
        {
            "hooks.preuse_bash_dispatch": lambda e: {},
            "hooks.em_presubmit_advisory": lambda e: env.context_only("PreToolUse", "hint"),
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
            "hooks.guard_agent_route_admission": lambda e: {},
            "hooks.guard_brief_prescribed_method": op("a", deny),
            "hooks.nudge_em_agent_dispatch": op("b", {}),
            "hooks.preuse_agent_dispatch": op("c", {}),
        },
    )
    assert ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Agent"}) == deny
    assert ran == ["a"]


def test_dispatch_event_raising_guard_is_told_and_the_later_ops_still_run(monkeypatch):
    def boom(e):
        raise RuntimeError("x")

    _stub_ops(
        monkeypatch,
        {
            "hooks.preuse_bash_dispatch": boom,
            "hooks.em_presubmit_advisory": lambda e: env.context_only("PreToolUse", "kept"),
        },
    )
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"})
    context = out["hookSpecificOutput"]["additionalContext"]
    assert context.endswith("\n[coordinator] kept") and "the shell guards crashed; allowed, not evaluated." in context
    assert "permissionDecision" not in out["hookSpecificOutput"]


def test_dispatch_event_holds_a_deny_in_the_outer_slot(monkeypatch):
    from coordinator_core.hooks import _preuse_phases as pp

    deny = env.deny("PreToolUse", "held")
    seen = []
    real = pp.hold_verdict
    monkeypatch.setattr(pp, "hold_verdict", lambda out, **how: (seen.append(out), real(out, **how)))
    _stub_ops(monkeypatch, {"hooks.preuse_bash_dispatch": lambda e: deny})
    assert ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"}) == deny
    assert seen == [deny]


def test_dispatch_event_deadline_after_the_guards_answers_what_they_said(monkeypatch):
    from coordinator_core.hooks import _preuse_phases as pp

    deny = env.deny("PreToolUse", "held")
    calls = []

    def fake_check(phase):
        calls.append(phase)
        if len(calls) == 2:
            raise pp.DeadlineStop(phase)

    monkeypatch.setattr(pp, "check_deadline", fake_check)
    # The only guard answered an advisory; the deadline trips before the next op.
    _stub_ops(
        monkeypatch,
        {
            "hooks.preuse_bash_dispatch": lambda e: env.context_only("PreToolUse", "a"),
            "hooks.em_presubmit_advisory": lambda e: deny,
        },
    )
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"})
    assert out["hookSpecificOutput"] == {"hookEventName": "PreToolUse", "additionalContext": "[coordinator] a"}


def test_workflow_row_resolves_in_manifest_order():
    assert ed.ops_for("PreToolUse", "Workflow") == (
        "hooks.guard_brief_prescribed_method",
        "hooks.nudge_em_agent_dispatch",
        "hooks.em_presubmit_advisory",
        "hooks.guard_corpus_first",
        "hooks.preuse_workflow_dispatch",
    )
    assert ed.ops_for("PreToolUse", "Agent") == (
        "hooks.guard_agent_route_admission",
        "hooks.guard_ue_specialist_advisory",
        "hooks.guard_brief_prescribed_method",
        "hooks.nudge_em_agent_dispatch",
        "hooks.preuse_agent_dispatch",
        "hooks.nudge_named_agent_report_delivery",
    )
    assert ed.ops_for("PreToolUse", "Monitor") == ("hooks.preuse_monitor_dispatch",)


_REGISTERED_EVENTS = (
    "SessionStart",
    "Stop",
    "SessionEnd",
    "SubagentStart",
    "SubagentStop",
    "UserPromptExpansion",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PreCompact",
    "PostToolUseFailure",
    "CwdChanged",
    "ConfigChange",
)


def test_every_registered_event_resolves_to_an_op():
    for event in _REGISTERED_EVENTS:
        subject = {"SessionStart": "startup", "PreToolUse": "Bash"}.get(event, "Read")
        assert ed.ops_for(event, subject), event


def test_session_start_rows_match_on_source_not_tool_name(monkeypatch):
    ran = []
    ops = ed.ops_for("SessionStart", "compact")
    assert ops == ("hooks.sessionstart_dispatch", "hooks.assert_em_role", "hooks.foreign_hook_warm")
    _stub_ops(monkeypatch, {op: (lambda e, op=op: ran.append(op)) for op in ops})
    ed.dispatch_event({"hook_event_name": "SessionStart", "source": "compact"})
    assert ran == list(ops)
    assert ed.dispatch_event({"hook_event_name": "SessionStart", "tool_name": "startup"}) == {}
    assert ran == list(ops)


def test_post_shell_and_read_rows():
    for tool in ("Bash", "PowerShell"):
        assert ed.ops_for("PostToolUse", tool) == (
            "hooks.postuse_subagent_compaction_warning",
            "hooks.postuse_stop_family_dispatch",
            "hooks.taskstop_launch_recorder",
            "agent_pipe.mailbox_advisory",
        )
    assert ed.ops_for("PostToolUse", "Read") == (
        "hooks.postuse_subagent_compaction_warning", "agent_pipe.mailbox_advisory",
    )


def test_no_op_is_listed_twice_for_one_frame():
    tools = {"", "mcp__project-rag__project_file"}
    for row in ed.EVENT_TABLE:
        tools.update(t for t in row.matcher.split("|") if t and "*" not in t)
    for event in _REGISTERED_EVENTS:
        for subject in tools:
            listed = [op for row in ed.rows_for(event, subject) for op in row.ops]
            assert len(listed) == len(set(listed)), (event, subject)


def test_stop_composed_and_script_only_legs_have_no_row():
    stop = ed.ops_for("Stop")
    assert stop == ("hooks.stop_dispatch", "hooks.guard_turn_intent")
    assert not [op for op in stop if op.startswith("hooks.plugin_leg_")]
    rowed = {op for row in ed.EVENT_TABLE for op in row.ops}
    assert not rowed & {
        "hooks.claude_external_registry",
        "hooks.sessionstart_async_dispatch",
        "hooks.session_start_codex_windowsapps_heal",
    }


def test_table_shape_and_ops_are_registered():
    assert ed.EVENT_TABLE
    for row in ed.EVENT_TABLE:
        assert row.event in _REGISTERED_EVENTS
        re.compile(row.matcher)
        if row.ops == ("agent_pipe.mailbox_advisory",):
            assert row.event == "PostToolUse" and row.advisory and not row.matcher
            assert ed._EVENT_LEGS[(row.event, row.ops[0])] is ed._mailbox
            assert row.ops[0] not in OP_MODULE_MAP
        else:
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
        "hooks.guard_engine_corpus_only",
        "hooks.guard_git_merge_dirty_tree",
        "hooks.guard_editor_python_direct",
        "hooks.em_presubmit_advisory",
        "hooks.preuse_python_thread_caps",
        "hooks.preuse_bash_bulk_cpu_priority",
        _SPAWN,
        _FAMILY,
    )
    assert ed.ops_for("PreToolUse", "PowerShell") == (
        "hooks.preuse_bash_dispatch",
        "hooks.guard_engine_corpus_only",
        "hooks.guard_git_merge_dirty_tree",
        "hooks.em_presubmit_advisory",
        "hooks.preuse_python_thread_caps",
        "hooks.preuse_bash_bulk_cpu_priority",
        _SPAWN,
        _FAMILY,
    )
    assert ed.ops_for("PreToolUse", "BashX") == ()
    assert ed.ops_for("PreToolUse", "Skill") == ("hooks.preuse_skill_dispatch",)
    assert ed.ops_for("Stop", None) == ed.ops_for("Stop", "anything")
    assert ed.ops_for("SessionStart", "Bash") == ()


def test_write_tools_count_the_probe_before_the_write_guards_run():
    for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        assert ed.ops_for("PreToolUse", tool) == (
            "hooks.em_presubmit_advisory",
            "hooks.preuse_write_dispatch",
            _WRITE,
            *(() if tool == "NotebookEdit" else (_CONFIG, _SYNTAX)),
        )


def test_post_agent_runs_ordered_legs_once():
    assert ed.ops_for("PostToolUse", "Agent") == (
        "hooks.postuse_subagent_compaction_warning",
        "hooks.agent_postuse_dispatch",
        "hooks.runtime_tripwire_em_check",
        "hooks.postuse_advisory_dispatch",
        "hooks.watchdog_undischarged_next_move",
        "agent_pipe.mailbox_advisory",
    )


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
        "hooks.postuse_subagent_compaction_warning",
        "hooks.postuse_stop_family_dispatch",
        "hooks.postuse_declaration_gate",
        "hooks.postuse_advisory_dispatch",
        "agent_pipe.mailbox_advisory",
        _README,
    )
    for tool in ("Bash", "PowerShell"):
        assert ed.ops_for("PreToolUse", tool)[-3:] == ("hooks.preuse_bash_bulk_cpu_priority", _SPAWN, _FAMILY)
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
            "hooks.em_presubmit_advisory": second,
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


def _repo(path):
    (path / ".git").mkdir(parents=True)
    (path / "docs" / "plans").mkdir(parents=True)
    (path / "docs" / "README.md").write_text("# Docs\n\n## Plans\n", encoding="utf-8")
    return path


def _named_agent(cwd) -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "tool_input": {
            "subagent_type": "coordinator:executor",
            "name": "worker-a",
            "description": "probe",
            "prompt": "Say hello.",
        },
        "cwd": str(cwd),
        "session_id": str(uuid.uuid4()),
        "env": {},
    }


def _exit_plan_mode(cwd) -> dict:
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": "ExitPlanMode",
        "tool_response": {"plan": "# Parity probe\n\nbody"},
        "cwd": str(cwd),
        "session_id": str(uuid.uuid4()),
        "env": {},
    }


def test_exit_plan_mode_writes_the_plan_and_readme_row(tmp_path):
    repo = _repo(tmp_path / "repo")
    out = ed.dispatch_event(_exit_plan_mode(repo))
    assert "PLAN PERSISTED" in out["hookSpecificOutput"]["additionalContext"]
    (plan,) = (repo / "docs" / "plans").rglob("*parity-probe*.md")
    assert re.search(r"\d{4}-\d{2}-\d{2}", plan.name)
    assert "body" in plan.read_text(encoding="utf-8")
    assert plan.name in (repo / "docs" / "README.md").read_text(encoding="utf-8")


@pytest.mark.deliberate_wall_clock(reason="the write is slower than the deadline; the call must not wait for it")
def test_slow_persist_past_the_deadline_still_writes_the_plan_in_a_live_process(tmp_path, monkeypatch):
    from coordinator_core.hooks import _preuse_phases as pp
    from coordinator_core.hooks import plan_persistence_check as ppc

    real_persist = ppc.persist_captured_plan
    real_merge = ed.merge_envelopes
    replied = threading.Event()
    chain_done = threading.Event()

    def slow_persist(*args, **kwargs):
        replied.wait(30)
        return real_persist(*args, **kwargs)

    def merge(*args):
        chain_done.set()
        return real_merge(*args)

    monkeypatch.setattr(ppc, "persist_captured_plan", slow_persist)
    monkeypatch.setattr(ed, "merge_envelopes", merge)
    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 3.0)
    repo = _repo(tmp_path / "repo")

    started = time.monotonic()
    assert ed.dispatch_event(_exit_plan_mode(repo)) == {}
    assert time.monotonic() - started < 10
    replied.set()
    assert chain_done.wait(60)
    (plan,) = (repo / "docs" / "plans").rglob("*parity-probe*.md")
    assert "body" in plan.read_text(encoding="utf-8")
    assert plan.name in (repo / "docs" / "README.md").read_text(encoding="utf-8")


def test_named_agent_keeps_allow_beside_the_rewrite(tmp_path):
    hso = ed.dispatch_event(_named_agent(tmp_path))["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "name" not in hso["updatedInput"]


def test_agent_in_a_git_cwd_carries_no_engine_ask_reminder(tmp_path):
    repo = _repo(tmp_path / "repo")
    hso = ed.dispatch_event(_named_agent(repo))["hookSpecificOutput"]
    assert "Reminder: engine-ask" not in hso.get("additionalContext", "")
    assert hso["permissionDecision"] == "allow"


def test_later_deny_replaces_a_kept_allow():
    rewrite = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "permissionDecisionReason": "rewritten",
            "updatedInput": {"a": 1},
        }
    }
    kept = ed.merge_envelopes("PreToolUse", [rewrite])["hookSpecificOutput"]
    assert (kept["permissionDecision"], kept["permissionDecisionReason"]) == ("allow", "rewritten")
    for deny in (env.deny("PreToolUse", "no"), {"decision": "block"}):
        hso = ed.merge_envelopes("PreToolUse", [rewrite, deny])["hookSpecificOutput"]
        assert hso.get("permissionDecision") != "allow"
        assert hso.get("permissionDecisionReason") != "rewritten"


def test_allow_is_dropped_outside_the_agent_rewrite(monkeypatch):
    def allow(updated):
        hso = {"hookEventName": "PreToolUse", "permissionDecision": "allow", "additionalContext": "x"}
        if updated:
            hso["updatedInput"] = {"a": 1}
        return lambda e: {"hookSpecificOutput": hso}

    _stub_ops(monkeypatch, {"hooks.rewrite_sendmessage_peer_name": allow(True)})
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "SendMessage"})
    assert out["hookSpecificOutput"]["updatedInput"] == {"a": 1}
    assert "permissionDecision" not in out["hookSpecificOutput"]

    _stub_ops(monkeypatch, {"hooks.preuse_agent_dispatch": allow(False)})
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Agent"})
    assert "permissionDecision" not in out["hookSpecificOutput"]


def test_each_script_leg_is_named_on_each_registered_tool():
    registered = {
        ("PreToolUse", "Bash"): [_SPAWN, _FAMILY],
        ("PreToolUse", "PowerShell"): [_SPAWN, _FAMILY],
        ("PreToolUse", "Write"): [_WRITE, _CONFIG, _SYNTAX],
        ("PreToolUse", "Edit"): [_WRITE, _CONFIG, _SYNTAX],
        ("PreToolUse", "MultiEdit"): [_WRITE, _CONFIG, _SYNTAX],
        ("PreToolUse", "NotebookEdit"): [_WRITE],
        ("PostToolUse", "Write"): [_README],
        ("PostToolUse", "Edit"): [_README],
        ("PostToolUse", "MultiEdit"): [_README],
        ("PostToolUse", "SendMessage"): [_ROUTE],
        ("PostToolUseFailure", "SendMessage"): [_ROUTE],
    }
    for (event, tool), legs in registered.items():
        ops = ed.ops_for(event, tool)
        assert [op for op in ops if op.startswith("hooks.plugin_leg_")] == legs, (event, tool)
        if event != "PreToolUse":
            assert ops[-1] == legs[0], (event, tool)


def test_no_engine_op_follows_a_plugin_leg():
    tools = {t for row in ed.EVENT_TABLE for t in row.matcher.split("|")} | {"mcp__project-rag__project_file"}
    for event in _REGISTERED_EVENTS:
        for tool in tools:
            legs = [op.startswith("hooks.plugin_leg_") for op in ed.ops_for(event, tool)]
            assert legs == sorted(legs), (event, tool)


def _spends_the_frame(ran):
    from coordinator_core.hooks import _preuse_phases as pp

    def _h(e):
        ran.append(e)
        while not pp.past_deadline():
            time.sleep(0.02)
        return env.no_advisory()

    return _h


def test_a_plugin_leg_that_spends_the_frame_costs_no_engine_check_its_deny(monkeypatch):
    from coordinator_core.hooks import _preuse_phases as pp

    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 3.0)
    ran = []
    deny = env.deny("PreToolUse", "editor")
    _stub_ops(monkeypatch, {_SPAWN: _spends_the_frame(ran), "hooks.guard_editor_python_direct": lambda e: deny})
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "x"}})
    assert out == deny
    assert ran == []


@pytest.mark.parametrize("how", ["spends", "hangs"])
def test_a_plugin_leg_that_spends_the_frame_loses_no_engine_rewrite(monkeypatch, stuck, how):
    from coordinator_core.hooks import _preuse_phases as pp

    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 3.0)
    leg = stuck[0] if how == "hangs" else _spends_the_frame([])
    rewrite = env.rewrite_input("PreToolUse", {"command": "capped"})
    _stub_ops(monkeypatch, {_SPAWN: leg, "hooks.preuse_python_thread_caps": lambda e: rewrite})
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "x"}})
    assert out["hookSpecificOutput"]["updatedInput"] == {"command": "capped"}


def _sleeping(seconds, answer):
    def _h(e):
        time.sleep(seconds)
        return answer

    return _h


@pytest.fixture
def stuck():
    """A handler that answers only once the test is over, and the events it has finished."""
    release, finished = threading.Event(), []

    def _h(e):
        release.wait(30)
        finished.append(e)
        return env.context_only("PreToolUse", "late")

    yield _h, finished
    release.set()


def test_a_stuck_advisory_leg_does_not_delay_a_later_deny(monkeypatch, stuck):
    from coordinator_core.telemetry import op_row_fields

    handler, finished = stuck
    deny = env.deny("PreToolUse", "guard")
    _stub_ops(
        monkeypatch,
        {
            "hooks.em_presubmit_advisory": handler,
            "hooks.preuse_write_dispatch": lambda e: deny,
        },
    )
    token = op_row_fields.begin()
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Write"})
    fields = op_row_fields.drain(token)
    assert out == deny
    assert finished == []
    assert fields["advisory_over_budget"] == "hooks.em_presubmit_advisory"


def test_two_stuck_advisory_legs_share_one_budget(monkeypatch, stuck):
    from coordinator_core.telemetry import op_row_fields

    handler, finished = stuck
    waits, real = [], ed._call_within

    def recorded(seconds, *args):
        waits.append(seconds)
        return real(seconds, *args)

    monkeypatch.setattr(ed, "_call_within", recorded)
    deny = env.deny("PreToolUse", "guard")
    _stub_ops(
        monkeypatch,
        {
            "hooks.guard_agent_route_admission": lambda e: {},
            "hooks.guard_ue_specialist_advisory": handler,
            "hooks.guard_brief_prescribed_method": lambda e: {},
            "hooks.nudge_em_agent_dispatch": handler,
            "hooks.preuse_agent_dispatch": lambda e: deny,
        },
    )
    token = op_row_fields.begin()
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Agent"})
    fields = op_row_fields.drain(token)
    assert out == deny
    assert finished == []
    assert waits[0] == ed._ADVISORY_BUDGET_S and waits[-1] < 0.1
    assert fields["advisory_over_budget"] == "hooks.guard_ue_specialist_advisory,hooks.nudge_em_agent_dispatch"


def test_an_advisory_leg_inside_the_budget_still_answers_and_rewrites(monkeypatch):
    seen = []
    _stub_ops(
        monkeypatch,
        {
            "hooks.em_presubmit_advisory": lambda e: env.rewrite_input("PreToolUse", {"file_path": "b"}),
            "hooks.preuse_write_dispatch": lambda e: seen.append(e["tool_input"]),
        },
    )
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": "a"}})
    assert seen == [{"file_path": "b"}]
    assert out["hookSpecificOutput"]["updatedInput"] == {"file_path": "b"}


def test_a_deadline_stop_in_a_capped_leg_stops_the_chain(monkeypatch):
    from coordinator_core.hooks import _preuse_phases as pp

    ran = []

    def stop(e):
        raise pp.DeadlineStop("x")

    _stub_ops(
        monkeypatch,
        {"hooks.em_presubmit_advisory": stop, "hooks.preuse_write_dispatch": lambda e: ran.append(e)},
    )
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Write"})
    assert "the Write guards did not finish; allowed, not evaluated." in out["systemMessage"]
    assert ran == []


def test_advisory_legs_after_the_last_deny_leg_are_not_capped(monkeypatch):
    _stub_ops(monkeypatch, {"hooks.preuse_python_thread_caps": _sleeping(0.8, env.context_only("PreToolUse", "slow"))})
    out = ed.dispatch_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"})
    assert out["hookSpecificOutput"]["additionalContext"] == "[coordinator] slow"


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
def test_a_route_leg_that_waits_to_the_deadline_loses_no_earlier_answer(monkeypatch, event):
    from coordinator_core.hooks import _preuse_phases as pp

    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 3.0)

    def waits(e):
        while not pp.past_deadline():
            time.sleep(0.02)
        return env.context_only(event, "route")

    earlier = "hooks.postuse_subagent_compaction_warning"
    if event == "PostToolUseFailure":
        earlier = "hooks.postusefailure_path_fault_advisory"
    _stub_ops(monkeypatch, {earlier: lambda e: env.context_only(event, "earlier"), _ROUTE: waits})
    out = ed.dispatch_event({"hook_event_name": event, "tool_name": "SendMessage"})
    assert out["hookSpecificOutput"]["additionalContext"] == "[coordinator] earlier\n[coordinator] route"


def test_a_plugin_leg_judges_the_command_as_the_caller_sent_it(monkeypatch):
    sent = "nohup python x.py &"
    seen = {}

    def spawn(event):
        seen["leg"] = event["tool_input"]["command"]
        return env.deny("PreToolUse", "detached") if seen["leg"] == sent else env.no_advisory()

    def later(event):
        seen["later"] = event["tool_input"]["command"]
        return env.no_advisory()

    first = ed.ops_for("PreToolUse", "Bash")[0]
    assert first != _SPAWN
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": sent}}
    table = {first: lambda e: env.rewrite_input("PreToolUse", {"command": f"nice -n 10 {sent}"}), _SPAWN: spawn}
    _stub_ops(monkeypatch, table)
    out = ed.dispatch_event(event)
    assert seen["leg"] == sent
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    _stub_ops(monkeypatch, {first: table[first], "hooks.preuse_python_thread_caps": later})
    ed.dispatch_event(event)
    assert seen["later"] == f"nice -n 10 {sent}"


def _stub_subagent_legs(monkeypatch, answer):
    """Stub the SubagentStart leg modules; returns the calls seen, in order."""
    from coordinator_core.hooks import subagent_start_leg as leg
    from coordinator_core.hooks.support import code_intel_push as push

    calls = []
    monkeypatch.setattr(leg, "effective_type", lambda e: "reviewer")
    monkeypatch.setattr(push, "code_intel_push", lambda *a: calls.append(("push", a)) or "duty")

    def fake_answer(event, text=""):
        calls.append(("answer", text))
        return answer()

    monkeypatch.setattr(leg, "subagent_start_answer", fake_answer)
    return calls


def test_subagent_start_runs_bookkeeping_and_start_text_once_and_joins_the_notice(monkeypatch):
    calls = _stub_subagent_legs(monkeypatch, lambda: env.context_only("SubagentStart", "start"))

    def never(e):
        raise AssertionError("registered handler ran for a mapped leg")

    _stub_ops(
        monkeypatch,
        {
            "hooks.track_dispatched_agents": never,
            "hooks.cater_subagent_start": never,
            "hooks.subagent_start_unreal_training_notice": lambda e: env.context_only("SubagentStart", "notice"),
        },
    )
    event = {"hook_event_name": "SubagentStart", "cwd": "c", "agent_type": "name", "plugin_root": "root"}
    out = ed.dispatch_event(event)
    assert calls == [("push", ("c", "name", "reviewer", "root")), ("answer", "duty")]
    assert out["hookSpecificOutput"]["additionalContext"] == "[coordinator] start\n[coordinator] notice"


def test_subagent_start_leg_that_raises_answers_nothing(monkeypatch):
    def boom():
        raise RuntimeError("x")

    _stub_subagent_legs(monkeypatch, boom)
    _stub_ops(monkeypatch, {})
    assert ed.dispatch_event({"hook_event_name": "SubagentStart", "plugin_root": "root"}) == {}


def test_subagent_start_text_survives_a_deadline_stop_at_a_later_row(monkeypatch):
    from coordinator_core.hooks import _preuse_phases as phases

    _stub_subagent_legs(monkeypatch, lambda: env.context_only("SubagentStart", "start"))
    _stub_ops(monkeypatch, {})

    def stop_at_the_notice(phase):
        if phase == "hooks.subagent_start_unreal_training_notice":
            raise phases.DeadlineStop(phase)

    monkeypatch.setattr(phases, "check_deadline", stop_at_the_notice)
    out = ed.dispatch_event({"hook_event_name": "SubagentStart", "plugin_root": "root"})
    assert out["hookSpecificOutput"]["additionalContext"] == "[coordinator] start"


def test_a_raising_duty_text_does_not_skip_the_bookkeeping(monkeypatch):
    from coordinator_core.hooks.support import code_intel_push as push

    calls = _stub_subagent_legs(monkeypatch, lambda: env.context_only("SubagentStart", "start"))

    def boom(*a):
        raise RuntimeError("x")

    monkeypatch.setattr(push, "code_intel_push", boom)
    _stub_ops(monkeypatch, {})
    out = ed.dispatch_event({"hook_event_name": "SubagentStart", "plugin_root": "root"})
    assert calls == [("answer", "")]
    assert out["hookSpecificOutput"]["additionalContext"] == "[coordinator] start"


def test_precompact_answers_plain_text_with_no_decision(monkeypatch):
    from coordinator_core.hooks import context_pressure_precompact as pre

    monkeypatch.setattr(pre, "run", lambda raw: "PM turns: here")
    out = ed.dispatch_event({"hook_event_name": "PreCompact", "trigger": "manual"})
    assert out == {"plainStdout": "PM turns: here"}
    assert "decision" not in out and "continue" not in out


def test_precompact_blank_or_raising_leg_reads_the_whole_event_and_answers_nothing(monkeypatch):
    import json

    from coordinator_core.hooks import context_pressure_precompact as pre

    event = {"hook_event_name": "PreCompact", "trigger": "manual"}
    seen = []

    def blank(raw):
        seen.append(json.loads(raw))
        return "  "

    monkeypatch.setattr(pre, "run", blank)
    assert ed.dispatch_event(event) == {}

    def boom(raw):
        seen.append(json.loads(raw))
        raise RuntimeError("x")

    monkeypatch.setattr(pre, "run", boom)
    assert ed.dispatch_event(event) == {}
    assert seen == [event, event]


def test_merge_passes_plain_stdout_through_as_a_top_level_key():
    assert ed.merge_envelopes("PreCompact", [env.plain_stdout("line")]) == {"plainStdout": "line"}
