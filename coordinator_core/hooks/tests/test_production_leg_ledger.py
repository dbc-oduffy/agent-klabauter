"""Tests for PRODUCTION_LEG_LEDGER: manifest coverage, entry shape and native-op resolution."""

from __future__ import annotations

import importlib.util
import json
import os
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

from coordinator_core.hooks.production_leg_ledger import (
    PRODUCTION_LEG_LEDGER,
    RECORDED_DIVERGENCES,
    LegEntry,
    RecordedDivergence,
)

_EVENTS = (
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "SessionStart",
    "SessionEnd",
    "Stop",
    "SubagentStart",
    "SubagentStop",
    "UserPromptSubmit",
    "UserPromptExpansion",
    "PreCompact",
    "CwdChanged",
    "ConfigChange",
)

#: The script legs of a non-tool event that stay scripts; each applies to every payload, so no door rule.
_UNRULED_SCRIPT_LEGS = frozenset({"claude_external_registry", "guard-home-root-write", "hook-launch-select"})

#: The legs registered only on events other than PreToolUse and PostToolUse.
_NON_TOOL_LEGS = frozenset(
    {
        "sessionstart-dispatch",
        "assert-em-role",
        "session-start-group-em-autoenter",
        "example-retrieval-repo-detect",
        "sessionstart-async-dispatch",
        "claude_external_registry",
        "hook-launch-select",
        "session-start-thread-caps",
        "session-start-codex-windowsapps-heal",
        "stop-dispatch",
        "track-dispatched-agents",
        "subagent-start-unreal-training-notice",
        "subagent-zero-tool-use-detect",
        "userpromptexpansion-dispatch",
        "runtime-tripwire-em-check",
        "em-engine-nag",
        "context-pressure-precompact",
        "postusefailure-cross-repo-memo-remediate",
        "postusefailure-path-fault-advisory",
        "nudge-cross-repo-cwd-boundary",
        "guard-config-change-hookstack-selfdefence",
    }
)

#: Snapshot of the script and then_script legs of the plugin manifest, used when
#: CLAUDE_PLUGIN_ROOT names no readable hooks/dispatch-manifest.json.
_PINNED_LEGS = _NON_TOOL_LEGS | frozenset(
    {
        "guard-recursive-grep-repo-root",
        "guard-home-root-write",
        "guard-self-clone-into-repo",
        "guard-runaway-spawn",
        "guard-grep-tool-scope",
        "guard-git-merge-dirty-tree",
        "guard-msys-ps-wait",
        "guard-family-stage-prompt-preamble",
        "guard-codex-exec-windows-sandbox",
        "em-presubmit-advisory",
        "preuse-search-rag-hint",
        "guard-corpus-first",
        "preuse-agent-dispatch",
        "preuse-monitor-dispatch",
        "preuse-sendmessage-dispatch",
        "nudge-named-agent-report-delivery",
        "preuse-skill-dispatch",
        "guard-loop-arming-cadence",
        "preuse-bash-bulk-cpu-priority",
        "preuse-workflow-dispatch",
        "guard-p4-no-submit-mcp",
        "preuse-write-dispatch",
        "pretooluse-config-abs-path-guard",
        "block-worktree-tool",
        "postuse-subagent-compaction-warning",
        "postuse-sendmessage-unimatrix-route",
        "postuse-stop-family-dispatch",
        "postuse-split-readme-autosync",
        "postuse-declaration-gate",
        "postuse-agent-dispatch",
        "example_retrieval_repo_abort_banner",
    }
)


def _manifest_legs() -> frozenset:
    root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if root:
        path = Path(root) / "hooks" / "dispatch-manifest.json"
        if path.is_file():
            manifest = json.loads(path.read_text(encoding="utf-8"))
            legs = set()
            for event in _EVENTS:
                for entry in manifest.get(event, []):
                    for key in ("script", "then_script"):
                        name = entry.get(key)
                        if name:
                            legs.add(name[:-3] if name.endswith(".py") else name)
            return frozenset(legs)
    return _PINNED_LEGS


def test_every_manifest_leg_is_in_the_ledger():
    missing = sorted(_manifest_legs() - set(PRODUCTION_LEG_LEDGER))
    assert not missing, f"production legs absent from PRODUCTION_LEG_LEDGER: {missing}"


def test_pinned_snapshot_is_covered_even_when_a_live_manifest_is_read():
    assert not (_PINNED_LEGS - set(PRODUCTION_LEG_LEDGER))


@pytest.mark.parametrize("leg", sorted(PRODUCTION_LEG_LEDGER))
def test_entry_sets_exactly_one_of_native_op_and_reason(leg):
    entry = PRODUCTION_LEG_LEDGER[leg]
    assert (entry.native_op is None) != (entry.reason is None)


def test_leg_entry_refuses_both_neither_and_a_placeholder_reason():
    with pytest.raises(ValueError):
        LegEntry(native_op="hooks.x", reason="because")
    with pytest.raises(ValueError):
        LegEntry()
    with pytest.raises(ValueError):
        LegEntry(reason="Not ported yet.")
    with pytest.raises(ValueError):
        LegEntry(native_op="hooks.x", platform="linux")
    assert LegEntry(native_op="hooks.x", platform="win32").native_ops == ("hooks.x",)


def test_contract_dispositions_named_by_the_plan():
    ledger = PRODUCTION_LEG_LEDGER
    assert ledger["guard-family-stage-prompt-preamble"].native_op is None
    assert not ledger["guard-home-root-write"].native_ops
    assert "plugin" in ledger["guard-home-root-write"].reason
    assert ledger["block-worktree-tool"].native_op == "hooks.block_worktree_tool"
    assert ledger["guard-runaway-spawn"].native_op is None
    assert ledger["preuse-write-dispatch"].native_op is None and ledger["preuse-write-dispatch"].reason
    assert ledger["em-presubmit-advisory"].native_op == "hooks.em_presubmit_advisory"
    assert ledger["guard-git-merge-dirty-tree"].native_op == "hooks.guard_git_merge_dirty_tree"
    assert ledger["guard-corpus-first"].native_op == "hooks.guard_corpus_first"
    assert ledger["example_retrieval_repo_abort_banner"].native_op == "hooks.project_rag_abort_banner"
    assert ledger["guard-msys-ps-wait"].platform == "win32"
    assert ledger["guard-codex-exec-windows-sandbox"].platform == "win32"


@pytest.mark.parametrize("leg", sorted(_NON_TOOL_LEGS))
def test_non_tool_event_leg_disposition(leg):
    entry = PRODUCTION_LEG_LEDGER[leg]
    if leg in _UNRULED_SCRIPT_LEGS:
        assert entry.native_op is None and entry.reason
    elif leg == "track-dispatched-agents":
        assert entry.native_ops == ("hooks.track_dispatched_agents", "hooks.cater_subagent_start")
    else:
        assert entry.native_op == "hooks." + leg.replace("-", "_")


def test_grep_scope_and_bulk_priority_dispositions():
    assert PRODUCTION_LEG_LEDGER["guard-grep-tool-scope"].native_op == "hooks.preuse_search_dispatch"
    assert PRODUCTION_LEG_LEDGER["preuse-bash-bulk-cpu-priority"].native_op == "hooks.preuse_bash_bulk_cpu_priority"


def test_recorded_divergences_name_a_ledger_leg_a_marker_and_a_reason():
    legs = {row.leg: row for row in RECORDED_DIVERGENCES}
    assert set(legs) == {
        "guard-home-root-write", "guard-loop-arming-cadence", "guard-runaway-spawn",
        "preuse-monitor-dispatch", "preuse-agent-dispatch", "preuse-workflow-dispatch",
        "preuse-bash-dispatch", "postuse-subagent-compaction-warning", "em-presubmit-advisory"}
    for row in RECORDED_DIVERGENCES:
        assert row.leg in PRODUCTION_LEG_LEDGER
        # An empty marker matches every answer, so it needs a native side to bound it.
        assert (row.marker or row.native_marker or row.native_only) and row.reason.strip()
    assert "plugin" in legs["guard-home-root-write"].reason
    assert legs["guard-home-root-write"].marker == "AN-AGENT-WRITE-TO-THE-HOME-ROOT-IS-REFUSED"
    assert legs["guard-home-root-write"].native_marker is None
    assert legs["guard-loop-arming-cadence"].marker == "loop-arming-cadence:"
    assert legs["guard-loop-arming-cadence"].native_marker is None


_HOSTED_LEGS = frozenset(
    {
        "guard-runaway-spawn",
        "guard-family-stage-prompt-preamble",
        "preuse-write-dispatch",
        "pretooluse-config-abs-path-guard",
        "postuse-sendmessage-unimatrix-route",
        "postuse-split-readme-autosync",
    }
)


#: A guard inside the write runner's leg, not a leg of the manifest: its op says the refusal the runner drops unsaid.
_RUNNER_GUARD_OPS = {"hooks.plugin_leg_guard_python_syntax_on_write": "guard-python-syntax-on-write"}


def test_the_hosted_legs_name_the_op_that_runs_their_script():
    from coordinator_core.hooks.plugin_script_legs import SCRIPT_LEGS

    hosted = {leg: entry.hosted_op for leg, entry in PRODUCTION_LEG_LEDGER.items() if entry.hosted_op}
    assert set(hosted) == _HOSTED_LEGS
    assert not set(_RUNNER_GUARD_OPS.values()) & (_manifest_legs() | set(PRODUCTION_LEG_LEDGER))
    assert {op: leg for leg, op in hosted.items()} | _RUNNER_GUARD_OPS == {op: row[0] for op, row in SCRIPT_LEGS.items()}
    assert all(map(_resolves, _RUNNER_GUARD_OPS))
    for leg, op in hosted.items():
        assert PRODUCTION_LEG_LEDGER[leg].native_op is None
        assert _resolves(op), f"{leg}: hosted op {op} does not resolve"


def test_hosted_op_is_refused_without_a_reason():
    with pytest.raises(ValueError):
        LegEntry(native_op="hooks.x", hosted_op="hooks.y")
    with pytest.raises(ValueError):
        LegEntry(reason="because", hosted_op=" ")
    assert LegEntry(reason="because", hosted_op="hooks.y").native_ops == ()


def test_recorded_divergence_refuses_a_placeholder_reason():
    with pytest.raises(ValueError):
        RecordedDivergence("l", "PreToolUse", "Write", "m", None, "Not ported yet.")


def test_the_launch_anchor_record_covers_both_shells_and_only_a_silent_native_answer():
    row = next(r for r in RECORDED_DIVERGENCES if r.leg == "preuse-bash-dispatch")
    assert (row.tool_regex, row.marker, row.native_marker) == ("Bash|PowerShell", "bump-foreign-repo-write", None)
    assert "CLAUDE_PROJECT_DIR" in row.reason


def test_recorded_divergence_exact_forms_refuse_a_mixed_or_empty_match():
    with pytest.raises(ValueError):
        RecordedDivergence("l", "PreToolUse", "Write", "m", "n", "why", native_only="c")
    with pytest.raises(ValueError):
        RecordedDivergence("l", "PreToolUse", "Write", "", None, "why")
    assert RecordedDivergence("l", "PreToolUse", "Write", "", None, "why", native_only="c").native_only == "c"


def test_the_monitor_record_holds_the_context_the_op_emits():
    from coordinator_core.hooks.preuse_monitor_dispatch import TIMER_ONLY_ADVISORY

    row = next(r for r in RECORDED_DIVERGENCES if r.leg == "preuse-monitor-dispatch")
    assert row.native_only == f"[coordinator] {TIMER_ONLY_ADVISORY}"


def _native_op_cases():
    for leg, entry in sorted(PRODUCTION_LEG_LEDGER.items()):
        for op in entry.native_ops:
            yield leg, op


def _resolves(op: str) -> bool:
    if op.startswith("hooks."):
        from coordinator_core.ops._registry_map import resolves

        return resolves(op)
    return importlib.util.find_spec(f"coordinator_core.{op}") is not None


@pytest.mark.parametrize("leg,op", list(_native_op_cases()))
def test_native_op_resolves(leg, op):
    assert _resolves(op), f"{leg}: native op {op} does not resolve"


_KNOWN_FIELDS = {"", "command", "file_path", "tool_input"}
_KNOWN_PROBES = {"", "em-only", "split-dir", "external-workspace", "python-launch"}


def test_every_reason_only_leg_has_a_rule_and_no_native_op_leg_has_one():
    from coordinator_core.hooks.production_leg_ledger import PRODUCTION_LEG_RULES

    ruled = {rule.leg for rule in PRODUCTION_LEG_RULES}
    reason_only = {leg for leg, entry in PRODUCTION_LEG_LEDGER.items() if entry.reason is not None}
    reason_only -= _UNRULED_SCRIPT_LEGS
    assert {leg for leg in PRODUCTION_LEG_LEDGER if any(fnmatchcase(leg, rule) for rule in ruled)} == reason_only
    assert not [rule for rule in ruled if not any(fnmatchcase(leg, rule) for leg in reason_only)]


def test_rules_are_well_formed_and_each_legs_rows_are_adjacent():
    from coordinator_core.hooks.production_leg_ledger import PRODUCTION_LEG_RULES

    seen: list[str] = []
    for rule in PRODUCTION_LEG_RULES:
        assert rule.events and rule.tools
        assert rule.field in _KNOWN_FIELDS
        assert rule.probe in _KNOWN_PROBES
        assert bool(rule.needles) == bool(rule.field), rule
        for event in rule.events.split("|"):
            assert event in {"PreToolUse", "PostToolUse", "PostToolUseFailure"}
        if not seen or seen[-1] != rule.leg:
            assert rule.leg not in seen, f"{rule.leg} rows are not adjacent"
            seen.append(rule.leg)


def test_a_rule_row_is_frozen():
    from dataclasses import FrozenInstanceError

    from coordinator_core.hooks.production_leg_ledger import PRODUCTION_LEG_RULES

    with pytest.raises(FrozenInstanceError):
        PRODUCTION_LEG_RULES[0].leg = "x"  # type: ignore[misc]
