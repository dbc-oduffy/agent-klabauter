"""
Tests for coordinator_core.contract.apply_base — the shared Tier-B apply
runner every mutating computed-skill assembler's own `apply()` composes
(DR-092's named un-defer trigger; B4 chunk C2).

`pickup_assemble/apply.py` is the first (and, at the time this suite was
written, only) real consumer — its own `coordinator_core/test_pickup_apply.py`
exercises this module's generic machinery indirectly through pickup's thin
wrappers. This suite tests `apply_base` DIRECTLY, against a synthetic
dispatch table with no pickup-specific concept (no `_CLI_DISPATCH`, no
handoff/memo classification) — proving the module's own claim that it holds
no domain opinion: `resolve_cli`/`execute_directives` take a dispatch table
as a plain parameter, and `scoped_commit` takes a `run_git` callable, never
importing or assuming anything pickup-shaped.

Six areas under test, mirroring apply_base's own structure:
  (a) `resolve_cli` — closed-dispatch-table resolution, unrecognized name.
  (b) `normalize_primitive_result` — bool/int return-convention normalization.
  (c) `order_by_depends_on` / `DirectiveDependencyCycle` — topological sort,
      cycle detection.
  (d) `disposition_resolves_directive` / `directive_gate_open` — the
      value-aware judgment-point predicate (a disposition being SET is not
      sufficient; its OWN `resolves` list must name the directive).
  (e) `execute_directives` — the full per-directive-halt seam: clean run,
      halted-at-judgment (mixed per-directive), claim-denied, transport-fail
      (cycle, unrecognized cli), partial-mutation (handler raises), and the
      `already_satisfied` skip-without-dispatch path.
  (f) `assert_in_repo_root` / `reject_path_traversal` / `scoped_commit` — path
      safety and the pathspec-scoped commit, via a recording fake `run_git`
      (no real git process — the pickup-side `test_pickup_assemble_scoped_
      commit.py` already covers the real-git integration path).

Spec backlink: coordinator-content-repo coordinator-content-repo:pln-b4-baton-branch-lifecycle-comp-780d48, chunk C2
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from coordinator_core.contract import apply_base


pytestmark = pytest.mark.complete


def _handler_ok(args: list[str], repo_root: Path) -> dict[str, Any]:
    return {"args": args, "repo_root": str(repo_root)}


def _handler_raises(args: list[str], repo_root: Path) -> dict[str, Any]:
    raise RuntimeError("synthetic handler failure")


_DISPATCH_TABLE = {"noop-cli": _handler_ok, "raising-cli": _handler_raises}


class TestResolveCli:
    def test_resolves_a_real_entry(self):
        assert apply_base.resolve_cli(_DISPATCH_TABLE, "noop-cli") is _handler_ok

    def test_unrecognized_name_raises(self):
        with pytest.raises(apply_base.UnrecognizedDirective):
            apply_base.resolve_cli(_DISPATCH_TABLE, "rm")

    def test_never_mutates_the_supplied_table(self):
        table = dict(_DISPATCH_TABLE)
        with pytest.raises(apply_base.UnrecognizedDirective):
            apply_base.resolve_cli(table, "unknown")
        assert table == _DISPATCH_TABLE


# ---------------------------------------------------------------------------
# (a2) resolve_op / assert_dispatchable — resolve_cli's exact refusal shape,
# for `directives[].op`. `ASSEMBLER_DISPATCHABLE` is monkeypatched per test
# (it is a MappingProxyType — immutable by design) rather than mutated.
# ---------------------------------------------------------------------------

_OP_DISPATCH_TABLE = {"handoff.stamp_phase": _handler_ok, "handoff.author_fork": _handler_ok}
_OP_DISPATCH_TABLE__SUBJECT_CLASS = "op-name"


class TestAssertDispatchable:
    def test_allowlisted_verb_returns_none(self, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"baton_assemble": frozenset({"handoff.stamp_phase"})},
        )
        assert apply_base.assert_dispatchable("baton_assemble", "handoff.stamp_phase") is None

    def test_verb_absent_from_assemblers_set_raises(self, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"baton_assemble": frozenset({"handoff.stamp_phase"})},
        )
        with pytest.raises(apply_base.UnrecognizedDirective):
            apply_base.assert_dispatchable("baton_assemble", "handoff.author_fork")

    def test_unknown_assembler_name_default_denies(self, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"baton_assemble": frozenset({"handoff.stamp_phase"})},
        )
        with pytest.raises(apply_base.UnrecognizedDirective):
            apply_base.assert_dispatchable("pickup_assemble", "handoff.stamp_phase")

    def test_shared_across_a_stand_in_second_caller(self, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"workday_complete": frozenset({"some-script-verb"})},
        )

        def _stand_in_resolve_cli(assembler_name: str, verb: str) -> str:
            apply_base.assert_dispatchable(assembler_name, verb)
            return verb

        assert _stand_in_resolve_cli("workday_complete", "some-script-verb") == "some-script-verb"
        with pytest.raises(apply_base.UnrecognizedDirective):
            _stand_in_resolve_cli("workday_complete", "other-verb")


class TestResolveOp:
    def test_happy_path_returns_the_same_adapter(self, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"baton_assemble": frozenset({"handoff.stamp_phase"})},
        )
        resolved = apply_base.resolve_op(_OP_DISPATCH_TABLE, "baton_assemble", "handoff.stamp_phase")
        assert resolved is _handler_ok

    def test_not_a_registered_op_at_all_raises(self, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"baton_assemble": frozenset({"handoff.stamp_phase"})},
        )
        with pytest.raises(apply_base.UnrecognizedDirective) as excinfo:
            apply_base.resolve_op(_OP_DISPATCH_TABLE, "baton_assemble", "handoff.does_not_exist")
        assert "no adapter for directive op" in str(excinfo.value)

    def test_registered_op_this_assembler_may_not_dispatch_raises(self, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"baton_assemble": frozenset({"handoff.stamp_phase"})},
        )
        with pytest.raises(apply_base.UnrecognizedDirective) as excinfo:
            apply_base.resolve_op(_OP_DISPATCH_TABLE, "baton_assemble", "handoff.author_fork")
        assert "dispatchable set" in str(excinfo.value)

    def test_the_two_refusal_reasons_are_distinct_messages(self, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"baton_assemble": frozenset({"handoff.stamp_phase"})},
        )
        with pytest.raises(apply_base.UnrecognizedDirective) as not_registered:
            apply_base.resolve_op(_OP_DISPATCH_TABLE, "baton_assemble", "no-such-op")
        with pytest.raises(apply_base.UnrecognizedDirective) as not_allowed:
            apply_base.resolve_op(_OP_DISPATCH_TABLE, "baton_assemble", "handoff.author_fork")
        assert str(not_registered.value) != str(not_allowed.value)

    def test_planted_un_allowlisted_op_reaches_nothing(self, monkeypatch):
        """AC's own bar: 'reaches nothing', not merely 'raises' — a
        NO-FALLTHROUGH check against the exact failure named in
        state/lessons/2026-08-04-an-allowlist-plus-a-fallthrough-dispatch-
        768ee75acafc.yaml (a gate-then-if-chain silently returning the last
        handler's success on a name that passes the gate but matches no
        branch)."""
        calls: list[str] = []

        def _tracking_handler(args, repo_root):
            calls.append("dispatched")
            return {}

        table = {"handoff.stamp_phase": _tracking_handler}
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"baton_assemble": frozenset()},
        )
        with pytest.raises(apply_base.UnrecognizedDirective):
            handler = apply_base.resolve_op(table, "baton_assemble", "handoff.stamp_phase")
            handler([], Path("."))
        assert calls == []

    def test_whole_run_fails_before_any_directive_executes(self, monkeypatch):
        calls: list[Any] = []

        def _tracking_handler(args, repo_root):
            calls.append(args)
            return {}

        table = {"noop-cli": _tracking_handler, "not-allowlisted": _tracking_handler}
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"baton_assemble": frozenset()},
        )
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "op": "not-allowlisted"},
        ]
        exit_code, report = apply_base.execute_directives(
            directives, [], Path("."), table, assembler_name="baton_assemble"
        )
        assert exit_code == apply_base.APPLY_EXIT_TRANSPORT_FAIL
        assert report["landed"] == []
        assert calls == []


class TestNormalizePrimitiveResult:
    def test_bool_true_passes_through(self):
        assert apply_base.normalize_primitive_result(True) is True

    def test_bool_false_passes_through(self):
        assert apply_base.normalize_primitive_result(False) is False

    def test_int_zero_is_success(self):
        assert apply_base.normalize_primitive_result(0) is True

    def test_nonzero_int_is_failure(self):
        assert apply_base.normalize_primitive_result(1) is False
        assert apply_base.normalize_primitive_result(-1) is False

    def test_unrecognized_type_raises(self):
        with pytest.raises(TypeError):
            apply_base.normalize_primitive_result("0")


class TestOrderByDependsOn:
    def test_stable_order_when_no_dependencies(self):
        directives = [{"id": "d1"}, {"id": "d2"}, {"id": "d3"}]
        ordered = apply_base.order_by_depends_on(directives)
        assert [d["id"] for d in ordered] == ["d1", "d2", "d3"]

    def test_dependency_forces_downstream_ordering(self):
        directives = [
            {"id": "d2", "depends_on": "d1"},
            {"id": "d1"},
        ]
        ordered = apply_base.order_by_depends_on(directives)
        assert [d["id"] for d in ordered] == ["d1", "d2"]

    def test_depends_on_naming_a_non_directive_id_is_ignored(self):
        directives = [{"id": "d1", "depends_on": "j1"}]
        ordered = apply_base.order_by_depends_on(directives)
        assert [d["id"] for d in ordered] == ["d1"]

    def test_cycle_raises_directive_dependency_cycle(self):
        directives = [
            {"id": "d1", "depends_on": "d2"},
            {"id": "d2", "depends_on": "d1"},
        ]
        with pytest.raises(apply_base.DirectiveDependencyCycle):
            apply_base.order_by_depends_on(directives)


_JP_TWO_WAY = {
    "id": "j1",
    "dispositions": [
        {"value": "accept", "resolves": ["d1"]},
        {"value": "reject", "resolves": []},
    ],
}


class TestDispositionResolvesDirective:
    def test_no_decision_entry_does_not_resolve(self):
        assert apply_base.disposition_resolves_directive(_JP_TWO_WAY, {}, "d1") is False

    def test_disposition_whose_resolves_names_the_directive(self):
        decisions = {"j1": {"disposition": "accept"}}
        assert apply_base.disposition_resolves_directive(_JP_TWO_WAY, decisions, "d1") is True

    def test_disposition_set_but_resolves_list_empty_does_not_resolve(self):
        decisions = {"j1": {"disposition": "reject"}}
        assert apply_base.disposition_resolves_directive(_JP_TWO_WAY, decisions, "d1") is False

    def test_disposition_resolving_a_different_directive_does_not_resolve_this_one(self):
        decisions = {"j1": {"disposition": "accept"}}
        assert apply_base.disposition_resolves_directive(_JP_TWO_WAY, decisions, "d2") is False


class TestDirectiveGateOpen:
    def test_no_depends_on_is_always_ready(self):
        ready, blocking = apply_base.directive_gate_open({"id": "d1"}, {}, {})
        assert ready is True
        assert blocking == []

    def test_unresolved_dependency_blocks(self):
        directive = {"id": "d1", "depends_on": "j1"}
        jp_by_id = {"j1": _JP_TWO_WAY}
        ready, blocking = apply_base.directive_gate_open(directive, jp_by_id, {})
        assert ready is False
        assert blocking == ["j1"]

    def test_resolved_dependency_opens_the_gate(self):
        directive = {"id": "d1", "depends_on": "j1"}
        jp_by_id = {"j1": _JP_TWO_WAY}
        decisions = {"j1": {"disposition": "accept"}}
        ready, blocking = apply_base.directive_gate_open(directive, jp_by_id, decisions)
        assert ready is True
        assert blocking == []

    def test_depends_on_naming_an_absent_judgment_point_never_gates(self):
        directive = {"id": "d1", "depends_on": "ghost"}
        ready, blocking = apply_base.directive_gate_open(directive, {}, {})
        assert ready is True
        assert blocking == []


class TestExecuteDirectives:
    def test_clean_run_dispatches_and_reports_landed(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli", "args": ["x"]}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert report["landed"] == ["d1"]
        assert report["results"][0]["detail"] == {"args": ["x"], "repo_root": str(tmp_path)}

    def test_already_satisfied_is_skipped_without_dispatch(self, tmp_path):
        directives = [{"id": "d1", "cli": "raising-cli", "already_satisfied": True}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert report["landed"] == ["d1"]
        assert report["results"][0]["already_satisfied"] is True
        assert report["results"][0]["detail"] is None

    def test_no_directives_no_judgment_points_is_a_clean_noop(self, tmp_path):
        exit_code, report = apply_base.execute_directives([], [], tmp_path, _DISPATCH_TABLE)
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert report["landed"] == []

    def test_no_directives_with_judgment_points_halts(self, tmp_path):
        exit_code, report = apply_base.execute_directives(
            [], [{"id": "j1"}], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert report["unresolved_judgment_points"] == ["j1"]

    def test_per_directive_halt_lets_ready_directives_still_land(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "noop-cli", "depends_on": "j1"},
        ]
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert report["landed"] == ["d1"]
        assert report["unresolved_judgment_points"] == ["j1"]
        assert report["declined_judgment_points"] == []

    def test_declining_disposition_lands_in_declined_not_unresolved(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "noop-cli", "depends_on": "j1"},
        ]
        decisions = {"j1": {"disposition": "reject"}}
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE, decisions=decisions
        )
        assert exit_code == apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert report["landed"] == ["d1"]
        assert report["declined_judgment_points"] == ["j1"]
        assert report["unresolved_judgment_points"] == []

    def test_disposition_naming_nothing_declared_is_unanswered_not_declined(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "noop-cli", "depends_on": "j1"},
        ]
        decisions = {"j1": {"disposition": "typo-value"}}
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE, decisions=decisions
        )
        assert exit_code == apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert report["unresolved_judgment_points"] == ["j1"]
        assert report["declined_judgment_points"] == []

    def test_all_declining_halt_is_keyed_on_exit_code_not_unresolved_list(self, tmp_path):
        directives = [{"id": "d2", "cli": "noop-cli", "depends_on": "j1"}]
        decisions = {"j1": {"disposition": "reject"}}
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE, decisions=decisions
        )
        assert exit_code == apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert report["landed"] == []
        assert report["unresolved_judgment_points"] == []

    def test_recommendation_key_is_never_a_control_flow_input(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli", "depends_on": "j1"}]
        bare = [_JP_TWO_WAY]
        with_recommendation = [{**_JP_TWO_WAY, "recommendation": "do it anyway"}]

        exit_bare, report_bare = apply_base.execute_directives(
            directives, bare, tmp_path, _DISPATCH_TABLE
        )
        exit_reco, report_reco = apply_base.execute_directives(
            directives, with_recommendation, tmp_path, _DISPATCH_TABLE
        )
        assert exit_bare == exit_reco
        assert report_bare["landed"] == report_reco["landed"]

    def test_claim_denied_short_circuits_before_any_dispatch(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli"}]
        exit_code, report = apply_base.execute_directives(
            directives,
            [],
            tmp_path,
            _DISPATCH_TABLE,
            resolve_claim_grant=lambda: {"verdict": "denied"},
        )
        assert exit_code == apply_base.APPLY_EXIT_CLAIM_DENIED
        assert report["landed"] == []

    def test_granted_with_warning_verdict_still_dispatches(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli"}]
        exit_code, report = apply_base.execute_directives(
            directives,
            [],
            tmp_path,
            _DISPATCH_TABLE,
            resolve_claim_grant=lambda: {"verdict": "granted-with-warning"},
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert report["landed"] == ["d1"]

    def test_dependency_cycle_is_transport_fail_with_nothing_landed(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli", "depends_on": "d2"},
            {"id": "d2", "cli": "noop-cli", "depends_on": "d1"},
        ]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_TRANSPORT_FAIL
        assert report["landed"] == []

    def test_unrecognized_cli_aborts_the_whole_run_pre_validation(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "rm"},
        ]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_TRANSPORT_FAIL
        assert report["landed"] == []

    def test_both_cli_and_op_present_aborts_the_whole_run_pre_validation(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"synthetic": frozenset({"noop-cli"})},
        )
        directives = [{"id": "d1", "cli": "noop-cli", "op": "noop-cli"}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, assembler_name="synthetic"
        )
        assert exit_code == apply_base.APPLY_EXIT_TRANSPORT_FAIL
        assert report["landed"] == []
        assert "both" in report["error"]

    def test_neither_cli_nor_op_present_aborts_the_whole_run_pre_validation(self, tmp_path):
        directives = [{"id": "d1"}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_TRANSPORT_FAIL
        assert report["landed"] == []

    def test_op_directive_resolves_through_resolve_op_and_dispatches(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"synthetic": frozenset({"noop-cli"})},
        )
        directives = [{"id": "d1", "op": "noop-cli", "args": ["x"]}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, assembler_name="synthetic"
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert report["landed"] == ["d1"]

    def test_op_directive_with_no_assembler_name_default_denies(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"synthetic": frozenset({"noop-cli"})},
        )
        directives = [{"id": "d1", "op": "noop-cli"}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_TRANSPORT_FAIL
        assert report["landed"] == []

    def test_op_directive_not_allowlisted_for_assembler_aborts(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            apply_base,
            "ASSEMBLER_DISPATCHABLE",
            {"synthetic": frozenset()},
        )
        directives = [{"id": "d1", "op": "noop-cli"}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, assembler_name="synthetic"
        )
        assert exit_code == apply_base.APPLY_EXIT_TRANSPORT_FAIL
        assert report["landed"] == []

    def test_handler_exception_is_partial_mutation_with_prior_landed_preserved(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "raising-cli"},
        ]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["landed"] == ["d1"]
        assert report["failed_directive"] == "d2"


class TestExecuteDirectivesContinueOnError:
    def test_default_still_halts_at_the_first_failure(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "raising-cli"},
            {"id": "d2", "cli": "noop-cli"},
        ]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["failed_directive"] == "d1"
        assert report["landed"] == []
        assert "failures" not in report

    def test_continue_on_error_collects_failures_and_lands_the_rest(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "raising-cli"},
            {"id": "d3", "cli": "noop-cli"},
        ]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, continue_on_error=True
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["landed"] == ["d1", "d3"]
        assert report["failed_directives"] == ["d2"]
        assert report["failures"] == [{"directive_id": "d2", "error": "synthetic handler failure"}]
        assert "failed_directive" not in report

    def test_continue_on_error_never_runs_compensators(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "raising-cli"},
        ]
        called = {"count": 0}
        compensators = {"d1": lambda directive, repo_root, detail: called.__setitem__("count", 1)}
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, compensators=compensators,
            continue_on_error=True,
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert called["count"] == 0
        assert "compensation" not in report

    def test_continue_on_error_clean_run_is_unchanged_ok(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli"}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, continue_on_error=True
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert report["landed"] == ["d1"]
        assert "failures" not in report

    def test_continue_on_error_reports_judgment_blocks_alongside_failures(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "raising-cli"},
            {"id": "d2", "cli": "noop-cli", "depends_on": "j1"},
        ]
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE, continue_on_error=True
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["failed_directives"] == ["d1"]
        assert report["unresolved_judgment_points"] == ["j1"]
        assert report["landed"] == []


class TestExecuteDirectivesCompensators:
    def test_fires_on_partial_mutation_in_reverse_landing_order(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "noop-cli"},
            {"id": "d3", "cli": "raising-cli"},
        ]
        order: list[str] = []
        compensators = {
            "d1": lambda directive, repo_root, detail: order.append("d1"),
            "d2": lambda directive, repo_root, detail: order.append("d2"),
        }
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, compensators=compensators
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert order == ["d2", "d1"]
        assert report["compensation"] == [
            {"directive_id": "d2", "attempted": True, "succeeded": True},
            {"directive_id": "d1", "attempted": True, "succeeded": True},
        ]
        assert report["failed_directive"] == "d3"
        assert report["landed"] == ["d1", "d2"]

    def test_does_not_fire_on_ok(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli"}]
        called = {"count": 0}
        compensators = {"d1": lambda directive, repo_root, detail: called.__setitem__("count", 1)}
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, compensators=compensators
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert called["count"] == 0
        assert "compensation" not in report

    def test_does_not_fire_on_halted_at_judgment(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "noop-cli", "depends_on": "j1"},
        ]
        called = {"count": 0}
        compensators = {"d1": lambda directive, repo_root, detail: called.__setitem__("count", 1)}
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE, compensators=compensators
        )
        assert exit_code == apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert called["count"] == 0
        assert "compensation" not in report

    def test_never_compensates_an_already_satisfied_directive(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli", "already_satisfied": True},
            {"id": "d2", "cli": "raising-cli"},
        ]
        called = {"count": 0}
        compensators = {"d1": lambda directive, repo_root, detail: called.__setitem__("count", 1)}
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, compensators=compensators
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert called["count"] == 0
        assert report["compensation"] == []

    def test_a_directive_with_no_registered_compensator_is_skipped(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "raising-cli"},
        ]
        called = {"count": 0}
        compensators = {"unrelated-id": lambda directive, repo_root, detail: called.__setitem__("count", 1)}
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, compensators=compensators
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert called["count"] == 0
        assert report["compensation"] == []

    def test_raising_compensator_is_recorded_and_does_not_mask_original_error(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "raising-cli"},
        ]

        def _raising_compensator(directive, repo_root, detail):
            raise RuntimeError("compensator boom")

        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, compensators={"d1": _raising_compensator}
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["error"] == "synthetic handler failure"
        assert report["failed_directive"] == "d2"
        assert report["compensation"] == [
            {"directive_id": "d1", "attempted": True, "succeeded": False, "error": "compensator boom"}
        ]

    def test_compensator_receives_the_directive_dict_and_detail(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli", "args": ["x"]},
            {"id": "d2", "cli": "raising-cli"},
        ]
        captured = {}

        def _compensator(directive, repo_root, detail):
            captured["directive"] = directive
            captured["repo_root"] = repo_root
            captured["detail"] = detail

        apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, compensators={"d1": _compensator}
        )
        assert captured["directive"] == directives[0]
        assert captured["repo_root"] == tmp_path
        assert captured["detail"] == {"args": ["x"], "repo_root": str(tmp_path)}


class TestExecuteDirectivesAdvisory:
    def test_advisory_failure_does_not_take_the_run_to_partial_mutation(self, tmp_path):
        directives = [{"id": "d1", "cli": "raising-cli", "advisory": True}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code != apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert exit_code == apply_base.APPLY_EXIT_OK

    def test_advisory_failure_does_not_block_remaining_directives(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "raising-cli", "advisory": True},
            {"id": "d2", "cli": "noop-cli"},
        ]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert report["landed"] == ["d2"]

    def test_advisory_failure_is_named_in_the_report(self, tmp_path):
        directives = [{"id": "d1", "cli": "raising-cli", "advisory": True}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert report["advisory_failures"] == [
            {"directive_id": "d1", "error": "synthetic handler failure"}
        ]

    def test_advisory_failure_does_not_invoke_a_registered_compensator(self, tmp_path):
        directives = [
            {"id": "d1", "cli": "noop-cli"},
            {"id": "d2", "cli": "raising-cli", "advisory": True},
        ]
        called: dict[str, int] = {}
        compensators = {"d1": lambda directive, repo_root, detail: called.__setitem__("count", 1)}
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE, compensators=compensators
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert "count" not in called
        assert "compensation" not in report

    def test_omitting_the_marker_is_the_pre_existing_partial_mutation_behaviour(self, tmp_path):
        directives = [{"id": "d1", "cli": "raising-cli"}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert "advisory_failures" not in report

    def test_a_clean_run_with_no_advisory_directive_omits_the_key_entirely(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli"}]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert "advisory_failures" not in report

    def test_earlier_advisory_failure_survives_a_later_partial_mutation(self, tmp_path):
        # An advisory directive fails first (recorded, run continues), then
        # a later NON-advisory directive fails (returns PARTIAL_MUTATION).
        # The earlier advisory failure must still be named in the report —
        # dropping it here is exactly the silent-swallow AC4 exists to stop.
        directives = [
            {"id": "d1", "cli": "raising-cli", "advisory": True},
            {"id": "d2", "cli": "raising-cli"},
        ]
        exit_code, report = apply_base.execute_directives(
            directives, [], tmp_path, _DISPATCH_TABLE
        )
        assert exit_code == apply_base.APPLY_EXIT_PARTIAL_MUTATION
        assert report["failed_directive"] == "d2"
        assert report["advisory_failures"] == [
            {"directive_id": "d1", "error": "synthetic handler failure"}
        ]


class TestAssertInRepoRoot:
    def test_in_repo_relative_path_resolves(self, tmp_path):
        resolved = apply_base.assert_in_repo_root(Path("state/foo.md"), tmp_path)
        assert resolved == (tmp_path / "state/foo.md").resolve()

    def test_out_of_repo_path_raises(self, tmp_path):
        with pytest.raises(apply_base.OutOfRepoPath):
            apply_base.assert_in_repo_root(Path("../../etc/passwd"), tmp_path)


class TestRejectPathTraversal:
    def test_bare_segment_passes_through(self):
        assert apply_base.reject_path_traversal("h1.md", label="basename") == "h1.md"

    @pytest.mark.parametrize("value", ["", "..", ".", "a/b", "a\\b"])
    def test_traversal_shaped_values_raise(self, value):
        with pytest.raises(apply_base.OutOfRepoPath):
            apply_base.reject_path_traversal(value, label="basename")


class _RecordingRunGit:

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], Path]] = []

    def __call__(self, args: list[str], cwd: Path):
        self.calls.append((args, cwd))
        if args[0] == "add":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:2] == ["diff", "--cached"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if args[0] == "commit":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args == ["rev-parse", "HEAD"]:
            return SimpleNamespace(returncode=0, stdout="deadbeef" * 5 + "\n", stderr="")
        raise AssertionError(f"unexpected git invocation: {args}")


class TestScopedCommit:
    def test_stages_and_commits_via_explicit_pathspec_only(self, tmp_path):
        run_git = _RecordingRunGit()
        sha = apply_base.scoped_commit(tmp_path, "state/h1.md", "apply: d1", run_git)

        assert sha == "deadbeef" * 5
        add_args = run_git.calls[0][0]
        assert add_args[0] == "add"
        assert add_args[-2:] == ["--", str((tmp_path / "state/h1.md").resolve())]
        commit_args = run_git.calls[2][0]
        assert commit_args[:3] == ["commit", "-m", "apply: d1"]
        assert commit_args[-2:] == ["--", str((tmp_path / "state/h1.md").resolve())]
        for args, cwd in run_git.calls:
            assert cwd == tmp_path

    def test_empty_artifact_path_is_a_noop(self, tmp_path):
        run_git = _RecordingRunGit()
        assert apply_base.scoped_commit(tmp_path, "", "apply: d1", run_git) is None
        assert run_git.calls == []

    def test_nothing_staged_after_add_returns_none(self, tmp_path):
        class _NoChangeRunGit(_RecordingRunGit):
            def __call__(self, args, cwd):
                if args[:2] == ["diff", "--cached"]:
                    self.calls.append((args, cwd))
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return super().__call__(args, cwd)

        run_git = _NoChangeRunGit()
        assert apply_base.scoped_commit(tmp_path, "state/h1.md", "apply: d1", run_git) is None
        assert not any(c[0][0] == "commit" for c in run_git.calls)

    def test_out_of_repo_artifact_path_raises_before_any_git_call(self, tmp_path):
        run_git = _RecordingRunGit()
        with pytest.raises(apply_base.OutOfRepoPath):
            apply_base.scoped_commit(tmp_path, "../../etc/passwd", "apply: d1", run_git)
        assert run_git.calls == []

    def test_add_failure_raises_runtime_error(self, tmp_path):
        def _failing_add(args, cwd):
            if args[0] == "add":
                return SimpleNamespace(returncode=1, stdout="", stderr="disk full")
            raise AssertionError(f"unexpected call after add failure: {args}")

        with pytest.raises(RuntimeError, match="git add"):
            apply_base.scoped_commit(tmp_path, "state/h1.md", "apply: d1", _failing_add)

    def test_non_lock_add_failure_fails_fast_with_zero_retries(self, tmp_path):
        calls: list[list[str]] = []

        def _failing_add(args, cwd):
            calls.append(args)
            if args[0] == "add":
                return SimpleNamespace(returncode=1, stdout="", stderr="disk full")
            raise AssertionError(f"unexpected call after add failure: {args}")

        with pytest.raises(RuntimeError, match="git add"):
            apply_base.scoped_commit(tmp_path, "state/h1.md", "apply: d1", _failing_add)

        assert len(calls) == 1

    def test_held_lock_on_add_retries_and_completes(self, tmp_path, monkeypatch):
        monkeypatch.setattr("coordinator_core.git_lock_retry.time.sleep", lambda *_a, **_k: None)
        add_calls: list[list[str]] = []

        def _flaky_run_git(args, cwd):
            if args[0] == "add":
                add_calls.append(args)
                if len(add_calls) == 1:
                    return SimpleNamespace(
                        returncode=128, stdout="",
                        stderr="fatal: Unable to create '.git/index.lock': File exists.",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if args[:2] == ["diff", "--cached"]:
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            if args[0] == "commit":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if args == ["rev-parse", "HEAD"]:
                return SimpleNamespace(returncode=0, stdout="deadbeef" * 5 + "\n", stderr="")
            raise AssertionError(f"unexpected git invocation: {args}")

        sha = apply_base.scoped_commit(tmp_path, "state/h1.md", "apply: d1", _flaky_run_git)

        assert sha == "deadbeef" * 5
        assert len(add_calls) == 2

    def test_held_lock_on_commit_retries_and_completes(self, tmp_path, monkeypatch):
        monkeypatch.setattr("coordinator_core.git_lock_retry.time.sleep", lambda *_a, **_k: None)
        commit_calls: list[list[str]] = []

        def _flaky_run_git(args, cwd):
            if args[0] == "add":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if args[:2] == ["diff", "--cached"]:
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            if args[0] == "commit":
                commit_calls.append(args)
                if len(commit_calls) == 1:
                    return SimpleNamespace(
                        returncode=128, stdout="",
                        stderr="fatal: Unable to create '.git/index.lock': File exists.",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if args == ["rev-parse", "HEAD"]:
                return SimpleNamespace(returncode=0, stdout="deadbeef" * 5 + "\n", stderr="")
            raise AssertionError(f"unexpected git invocation: {args}")

        sha = apply_base.scoped_commit(tmp_path, "state/h1.md", "apply: d1", _flaky_run_git)

        assert sha == "deadbeef" * 5
        assert len(commit_calls) == 2

    def test_exhausted_lock_contention_on_add_still_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr("coordinator_core.git_lock_retry.time.sleep", lambda *_a, **_k: None)
        add_calls: list[list[str]] = []

        def _always_locked(args, cwd):
            if args[0] == "add":
                add_calls.append(args)
                return SimpleNamespace(
                    returncode=128, stdout="",
                    stderr="fatal: Unable to create '.git/index.lock': File exists.",
                )
            raise AssertionError(f"unexpected call: {args}")

        with pytest.raises(RuntimeError, match="git add"):
            apply_base.scoped_commit(tmp_path, "state/h1.md", "apply: d1", _always_locked)

        from coordinator_core.git_lock_retry import DEFAULT_MAX_ATTEMPTS

        assert len(add_calls) == DEFAULT_MAX_ATTEMPTS


class TestDecisionsShorthandNormalization:
    """A bare-string `--decisions` value used to read as "no disposition
    chosen": the directive stayed gated and the run reported the judgment
    point UNRESOLVED, indistinguishable from a genuine withheld
    authorization. That is how `backlog-grind-assemble apply bug-blitz
    --wave-path ... --granularity per-item` silently landed no commit
    directive (bug-blitz run bb-20260831-100946)."""

    def test_bare_string_disposition_resolves_the_directive(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli", "depends_on": "j1"}]
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE, decisions={"j1": "accept"}
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert report["landed"] == ["d1"]

    def test_bare_string_naming_a_non_resolving_disposition_still_gates(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli", "depends_on": "j1"}]
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE, decisions={"j1": "reject"}
        )
        assert exit_code == apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert report["declined_judgment_points"] == ["j1"]
        assert report["unresolved_judgment_points"] == []

    def test_object_form_is_never_rewritten(self):
        entry = {"disposition": "accept", "note": "kept"}
        normalized, malformed = apply_base.normalize_decisions({"j1": entry})
        assert normalized["j1"] is entry
        assert malformed == []

    def test_object_with_disposition_and_value_payload_is_not_rewritten(self):
        entry = {"disposition": "override", "value": "v0.16.0"}
        normalized, malformed = apply_base.normalize_decisions({"j1": entry})
        assert normalized["j1"] is entry
        assert malformed == []

    def test_value_only_entry_resolves_like_disposition(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli", "depends_on": "j1"}]
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE,
            decisions={"j1": {"value": "accept"}},
        )
        assert exit_code == apply_base.APPLY_EXIT_OK
        assert report["landed"] == ["d1"]

    def test_value_only_entry_naming_a_non_resolving_value_still_gates(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli", "depends_on": "j1"}]
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE,
            decisions={"j1": {"value": "reject"}},
        )
        assert exit_code == apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT
        assert report["declined_judgment_points"] == ["j1"]

    def test_dict_without_disposition_or_value_refuses_naming_key_and_shapes(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli", "depends_on": "j1"}]
        for bad in ({}, {"note": "x"}):
            exit_code, report = apply_base.execute_directives(
                directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE, decisions={"j1": bad}
            )
            assert exit_code == apply_base.APPLY_EXIT_TRANSPORT_FAIL
            assert "j1" in report["error"]
            assert '{"value"' in report["error"]
            assert '{"disposition"' in report["error"]
            assert report["landed"] == []

    def test_non_str_non_dict_entry_refuses_the_whole_run_by_name(self, tmp_path):
        directives = [{"id": "d1", "cli": "noop-cli", "depends_on": "j1"}]
        exit_code, report = apply_base.execute_directives(
            directives, [_JP_TWO_WAY], tmp_path, _DISPATCH_TABLE, decisions={"j1": 42}
        )
        assert exit_code == apply_base.APPLY_EXIT_TRANSPORT_FAIL
        assert "j1" in report["error"]
        assert report["landed"] == []


class TestExitCodeLabel:
    """AC2: the failure-path oracle for apply_base's own `exit_code_label`.
    Every ladder constant maps to its own name; rung 2 (`CLAIM_DENIED`) plus
    a `budget_breach` report key maps to `BUDGET_BREACH`; rung 2 without the
    key keeps `CLAIM_DENIED`; the post-loop breach on OK/HALTED_AT_JUDGMENT
    keeps its ladder name; an unrecognized int returns `None`."""

    def test_ok_maps_to_its_own_name(self):
        assert apply_base.exit_code_label(apply_base.APPLY_EXIT_OK) == "OK"

    def test_halted_at_judgment_maps_to_its_own_name(self):
        assert (
            apply_base.exit_code_label(apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT)
            == "HALTED_AT_JUDGMENT"
        )

    def test_claim_denied_without_budget_breach_key_keeps_its_ladder_name(self):
        assert (
            apply_base.exit_code_label(apply_base.APPLY_EXIT_CLAIM_DENIED, {"error": "denied"})
            == "CLAIM_DENIED"
        )

    def test_claim_denied_with_no_report_keeps_its_ladder_name(self):
        assert apply_base.exit_code_label(apply_base.APPLY_EXIT_CLAIM_DENIED) == "CLAIM_DENIED"

    def test_claim_denied_with_budget_breach_key_labels_budget_breach(self):
        assert (
            apply_base.exit_code_label(
                apply_base.APPLY_EXIT_CLAIM_DENIED, {"budget_breach": "over budget"}
            )
            == "BUDGET_BREACH"
        )

    def test_transport_fail_maps_to_its_own_name(self):
        assert (
            apply_base.exit_code_label(apply_base.APPLY_EXIT_TRANSPORT_FAIL) == "TRANSPORT_FAIL"
        )

    def test_partial_mutation_maps_to_its_own_name(self):
        assert (
            apply_base.exit_code_label(apply_base.APPLY_EXIT_PARTIAL_MUTATION)
            == "PARTIAL_MUTATION"
        )

    def test_ok_with_budget_breach_key_keeps_ladder_name_not_budget_breach(self):
        """The post-loop breach (census Q11): OK/HALTED_AT_JUDGMENT with a
        `budget_breach` key keeps its ladder name -- that run already
        finished, unlike the pre-mutation rung-2 refusal."""
        assert (
            apply_base.exit_code_label(apply_base.APPLY_EXIT_OK, {"budget_breach": "over budget"})
            == "OK"
        )

    def test_halted_at_judgment_with_budget_breach_key_keeps_ladder_name(self):
        assert (
            apply_base.exit_code_label(
                apply_base.APPLY_EXIT_HALTED_AT_JUDGMENT, {"budget_breach": "over budget"}
            )
            == "HALTED_AT_JUDGMENT"
        )

    def test_unrecognized_int_returns_none(self):
        assert apply_base.exit_code_label(99) is None
