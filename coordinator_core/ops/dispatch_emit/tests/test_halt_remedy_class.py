"""Each UE-retrieval halt kind classifies in halt_remedy_class and validates in the vendored wake-digest schema."""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.ops.dispatch_emit import wake_digest as wd

UE_KINDS = (
    "ue_retrieval_missing",
    "ue_retrieval_check_failed",
    "project_rag_outage_reported",
    "ue_phase_retrieval_missing",
)


def _digest(**extra) -> dict:
    d = {
        "schema": "doe-wake-digest", "version": 1, "kind": "close",
        "plan": {"path": "docs/plans/x.md", "deliverable_id": None},
        "outcome": "complete",
        "criterion": {"status": "met", "observation": None, "sidecar": None},
        "decision_required": None, "em_may_think_differently": [], "overflow": 0,
        "deviations": [], "assembled_by": "code",
        "counts": {"reviewers": 0, "findings_applied": 0, "escalations": 0, "preflight_findings": 0},
        "next_action": {"kind": "none", "op": None, "params": None},
    }
    d.update(extra)
    return d


def _halted_by(kind: str, **overrides) -> dict:
    h = {
        "halted": kind, "cause": kind, "friction_count": 1, "reports": ["project-rag is down"],
        "agents": [{
            "agent_id": "a1", "agent_type": "coordinator:sizing-scout", "label": "sizing",
            "rag_calls": 0, "ue_calls": 0, "denies": 1, "metrics_rows": 1,
        }],
    }
    h.update(overrides)
    return h


def test_constants_carry_the_kind_strings() -> None:
    assert (
        hrc.HALT_UE_RETRIEVAL_MISSING,
        hrc.HALT_UE_RETRIEVAL_CHECK_FAILED,
        hrc.HALT_PROJECT_RAG_OUTAGE_REPORTED,
        hrc.HALT_UE_PHASE_RETRIEVAL_MISSING,
    ) == UE_KINDS


@pytest.mark.parametrize("kind", UE_KINDS)
def test_kind_classifies_as_decision_with_an_irreversible_reason(kind: str) -> None:
    assert hrc.HALT_REMEDY[kind] == (hrc.DECISION, None)
    assert not hrc.is_mechanical(kind)
    assert hrc.is_irreversible(kind)
    with pytest.raises(ValueError):
        hrc.remedy_or_halt(kind, lambda n: n, lambda f: f)


@pytest.mark.parametrize("kind", UE_KINDS)
def test_kind_validates_against_the_wake_digest_schema(kind: str) -> None:
    assert wd.validate_doe_digest(_digest(halted_by=_halted_by(kind))) == []


@pytest.mark.parametrize("kind", UE_KINDS)
def test_a_null_agent_type_validates(kind: str) -> None:
    h = _halted_by(kind)
    h["agents"][0]["agent_type"] = None
    assert wd.validate_doe_digest(_digest(halted_by=h)) == []


def test_foreign_red_is_mechanical_while_bare_review_blocked_stays_decision() -> None:
    assert hrc.HALT_REMEDY["review_blocked-foreign_red"] == (
        hrc.MECHANICAL,
        "foreign-red-fix-leg-then-attribute",
    )
    assert hrc.is_mechanical("review_blocked-foreign_red")
    assert hrc.HALT_REMEDY["review_blocked"] == (hrc.DECISION, None)
    assert not hrc.is_mechanical("review_blocked")


@pytest.mark.parametrize("kind", ("test_infra_failure", "targeted-tests-failed", "ledger-unmet-acceptance-red"))
def test_a_red_kind_is_mechanical_red_fix_and_not_irreversible(kind: str) -> None:
    assert hrc.RED_FIX_REMEDY == "red-fix-leg-then-retest"
    assert hrc.HALT_REMEDY[kind] == (hrc.MECHANICAL, hrc.RED_FIX_REMEDY)
    assert hrc.is_mechanical(kind)
    assert not hrc.is_irreversible(kind)
    assert hrc.remedy_or_halt(kind, lambda n: ("remedy", n), lambda f: ("halt", f)) == ("remedy", 1)


@pytest.mark.parametrize(
    ("kind", "predicate"),
    (
        ("review_blocked-failing_test", "retest-green"),
        ("run_owned_collection_failure", "retest-green"),
        ("mirror_busy", "mirror-slot-free"),
        ("co_tenant_wait", "co-tenant-gone"),
        ("co_tenant_dependency", "co-tenant-gone"),
        ("uncommitted_foreign_dependency", "co-tenant-gone"),
    ),
)
def test_a_wait_or_failing_test_kind_is_mechanical_with_a_cause_predicate(kind: str, predicate: str) -> None:
    assert hrc.is_mechanical(kind)
    assert not hrc.is_irreversible(kind)
    assert hrc.CAUSE_CLEARED[kind] == predicate


def test_mirror_busy_is_a_mechanical_wait_that_is_not_a_zero_collected_retest() -> None:
    assert hrc.HALT_REMEDY["mirror_busy"] == (hrc.MECHANICAL, "wait-for-mirror-slot-then-retest")
    assert hrc.CAUSE_CLEARED["mirror_busy"] == "mirror-slot-free"
    assert hrc.CAUSE_CLEARED["mirror_busy"] != "retest-green"
    assert hrc.CAUSE_CLEARED["test_infra_failure"] == "retest-green"


def test_cause_cleared_maps_only_registered_kinds_to_known_predicates() -> None:
    assert set(hrc.CAUSE_CLEARED.values()) == {
        "head-moved", "co-tenant-gone", "retest-green", "usage-window-reset", "human-answer-recorded",
        "mirror-slot-free",
    }
    assert set(hrc.CAUSE_CLEARED) <= set(hrc.HALT_REMEDY)
    assert "review_blocked" not in hrc.CAUSE_CLEARED


def test_test_relay_invalid_is_mechanical_refire_with_no_cause_predicate() -> None:
    from coordinator_core.ops.dispatch_emit.ask_compose import HALT_TEST_RELAY_INVALID

    assert HALT_TEST_RELAY_INVALID == "test_relay_invalid"
    assert hrc.HALT_REMEDY[HALT_TEST_RELAY_INVALID] == (hrc.MECHANICAL, "refire-resumes-kept-work")
    assert hrc.is_mechanical(HALT_TEST_RELAY_INVALID)
    assert not hrc.is_irreversible(HALT_TEST_RELAY_INVALID)
    # A refire, not a retest-green pause: no CAUSE_CLEARED entry, so it stays surfaced.
    assert HALT_TEST_RELAY_INVALID not in hrc.CAUSE_CLEARED


def test_live_leg_slot_wait_is_mechanical_and_routes_through_remedy_or_halt() -> None:
    assert hrc.HALT_REMEDY["live-leg-slot-wait"] == (hrc.MECHANICAL, "refire-after-slot-grant")
    assert hrc.is_mechanical("live-leg-slot-wait")
    assert not hrc.is_irreversible("live-leg-slot-wait")
    assert hrc.remedy_or_halt("live-leg-slot-wait", lambda n: ("remedy", n), lambda f: ("halt", f)) == ("remedy", 1)


def test_leg_timed_out_is_mechanical_and_cleared_by_a_green_retest() -> None:
    assert hrc.HALT_REMEDY["test-leg-timed-out"] == (hrc.MECHANICAL, "landing-runs-targeted-retest")
    assert hrc.CAUSE_CLEARED["test-leg-timed-out"] == "retest-green"
    assert not hrc.is_irreversible("test-leg-timed-out")


def test_leg_indeterminate_reuses_the_retest_remedy_and_is_cleared_by_a_green_retest() -> None:
    assert hrc.HALT_REMEDY["test-leg-indeterminate"] == (hrc.MECHANICAL, "landing-runs-targeted-retest")
    assert hrc.HALT_REMEDY["test-leg-indeterminate"] == hrc.HALT_REMEDY["test-leg-timed-out"]
    assert hrc.CAUSE_CLEARED["test-leg-indeterminate"] == "retest-green"
    assert not hrc.is_irreversible("test-leg-indeterminate")


def test_an_unregistered_kind_is_still_refused_by_the_schema() -> None:
    assert wd.validate_doe_digest(_digest(halted_by=_halted_by("ue_invented_kind"))) != []
    assert wd.validate_doe_digest(_digest(halted_by=_halted_by(UE_KINDS[0], invented=1))) != []


def test_engine_path_fault_is_mechanical_and_not_the_red_fix_remedy() -> None:
    cls, remedy = hrc.HALT_REMEDY["engine_path_fault"]
    assert cls == hrc.MECHANICAL
    assert remedy == "engine-defect-path-resolution"
    assert remedy != hrc.RED_FIX_REMEDY
    assert hrc.HALT_REMEDY["test_infra_failure"] == (hrc.MECHANICAL, hrc.RED_FIX_REMEDY)
    assert not hrc.is_irreversible("engine_path_fault")


def _node(program: str) -> object:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    out = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, timeout=30, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout.strip())


_MIRROR_BUSY_VERDICT = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": "mirror_busy"}


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    ("cause", "kind"),
    (("mirror_busy", "mirror_busy"), ("test_infra_failure", "test_infra_failure"), ("zero-collected", "test_infra_failure")),
)
def test_review_reverify_zero_run_halts_mirror_busy_only_for_the_mirror_busy_cause(cause: str, kind: str) -> None:
    reverify = {**_MIRROR_BUSY_VERDICT, "zero_run_cause": cause}
    halted = _node(
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._review_test_infra_halt_js(None) + "\nconsole.log(JSON.stringify(_halted));\n"
    )
    assert halted["halted"] == kind
    if kind == "mirror_busy":
        assert "dispatch.paused_runs" in halted["next_action"]
        assert ask_compose.MIRROR_BUSY_HALT == "mirror_busy"


_TEST_RAN_DECL = (
    f"const {ask_compose._TEST_RAN_FN} = () => {ask_compose._TEST_RAN_JS};\n"
    f"const _selMissingPaths = {ask_compose._SELECTED_MISSING_PATHS_JS};"
)


def _landing_halt(test_result: dict) -> dict:
    snippet = ask_compose._test_verdict_empty_halt_js("state/sizings/x.yaml").replace("TEST_GUARD", "_TEST_GUARD")
    helpers, rest = snippet.split("    if (!_halted", 1)
    body = rest.split("&& (_TEST_GUARD) && ", 1)[1]
    program = (
        f"{_TEST_RAN_DECL}\n{helpers}\nconst _TEST_GUARD = true;\n"
        f"let _halted = null, _runId = 'r', _testResult = {json.dumps(test_result)};\n"
        f"if (!_halted && (_TEST_GUARD) && {body}\nconsole.log(JSON.stringify(_halted));\n"
    )
    return _node(program)


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    ("cause", "kind"),
    (("mirror_busy", "mirror_busy"), ("test_infra_failure", "test_infra_failure"), ("zero-collected", "test_infra_failure")),
)
def test_landing_test_leg_zero_run_halts_mirror_busy_only_for_the_mirror_busy_cause(cause: str, kind: str) -> None:
    halted = _landing_halt({"status": "error", "tests_run": 0, "zero_run_cause": cause, "sidecar_path": "a.md"})
    assert halted["halted"] == kind
    if kind == "mirror_busy":
        assert "dispatch.paused_runs" in halted["next_action"]


def test_a_chain_emit_refusal_halt_kind_is_mechanical_and_its_refire_names_the_same_sizing() -> None:
    from coordinator_core.ops.dispatch_emit import halt_refire

    assert hrc.HALT_REMEDY["nested_refused"] == (hrc.MECHANICAL, "halt-record-carries-refire-next-action")
    assert not hrc.is_irreversible("nested_refused")
    call = "coordinator-invoke engine_ask.submit '{\"run_id\":\"r1\",\"sizing\":\"state/sizings/s.yaml\"}'"
    env = halt_refire.refire_next_action(
        call=call, run_id="r1", sizing="state/sizings/s.yaml", halted="nested_refused", op="engine_ask.submit", host="claude",
    )
    assert env["kind"] == halt_refire.REFIRE_KIND
    assert env["resume"]["sizing"] == "state/sizings/s.yaml" and env["resume"]["halted"] == "nested_refused"
    assert "state/sizings/s.yaml" in env["call"]


def test_an_unclassified_halt_kind_is_still_not_mechanical() -> None:
    assert not hrc.is_mechanical("chain-emit-never-registered")
    assert hrc.HALT_REMEDY["provider_refusal"] == (hrc.DECISION, None)


def test_stranded_green_unlanded_is_a_registered_mechanical_halt_kind() -> None:
    assert hrc.HALT_REMEDY["stranded_green_unlanded"] == (hrc.MECHANICAL, "halt-record-carries-refire-next-action")
    assert ask_compose.HALT_STRANDED_GREEN_UNLANDED in hrc.HALT_REMEDY
    assert not hrc.is_irreversible("stranded_green_unlanded")


@pytest.mark.parametrize("kind", ["fix-leg-out-of-scope", "fix-leg-scope-unmeasured"])
def test_a_fix_leg_scope_halt_is_a_registered_mechanical_kind_the_composer_emits(kind: str) -> None:
    from coordinator_core.ops.dispatch_emit import land_refusal_registry
    from coordinator_core.ops.dispatch_emit.self_correction import (
        HALT_FIX_LEG_OUT_OF_SCOPE,
        HALT_FIX_LEG_SCOPE_UNMEASURED,
    )

    assert kind in (HALT_FIX_LEG_OUT_OF_SCOPE, HALT_FIX_LEG_SCOPE_UNMEASURED)
    assert hrc.HALT_REMEDY[kind] == (hrc.MECHANICAL, "halt-record-carries-refire-next-action")
    assert not hrc.is_irreversible(kind)
    assert land_refusal_registry.LAND_REFUSAL_REGISTRY[kind].kind == "park"


def test_research_handoff_halt_is_routing_not_a_human_answer_wait() -> None:
    assert hrc.CAUSE_CLEARED.get("research") != "human-answer-recorded"
    assert hrc.CAUSE_CLEARED["room"] == "human-answer-recorded"
    assert hrc.CAUSE_CLEARED["split"] == "human-answer-recorded"


@pytest.mark.parametrize("kind", [
    "objective_impossible", "needs_context", "stop_rule", "provider_refusal", "stage_agent_refused",
    "out-of-worktree", "halt-on-run-owned-merge",
])
def test_a_stop_a_restart_would_meet_again_waits_for_an_answer(kind: str) -> None:
    assert hrc.CAUSE_CLEARED[kind] == "human-answer-recorded"


@pytest.mark.parametrize("kind", ["commit", "ledger-check", "died_mid_stage", "minted_without_dispatch"])
def test_a_wrapper_or_dead_run_kind_is_mechanical(kind: str) -> None:
    assert hrc.is_mechanical(kind) and not hrc.is_irreversible(kind)


def test_a_met_stop_rule_waits_for_an_answer() -> None:
    assert hrc.HALT_REMEDY["stop_rule"] == (hrc.DECISION, None)
    assert hrc.is_irreversible("stop_rule") and hrc.CAUSE_CLEARED["stop_rule"] == "human-answer-recorded"


@pytest.mark.parametrize("kind", ["commit", "ledger-check"])
@pytest.mark.parametrize(
    "reason, inner",
    [
        ("peer-contested: a.py holds a live peer's lines", "peer-contested"),
        ("land-not-landed: peer-contested: a.py", "peer-contested"),
        ("criterion not_met: live parity not shown", "criterion_not_met"),
        ("review blocked: one finding rejects the design", "review_blocked"),
        ("review blocked by 2 failing test(s): t/test_research_belt.py::test_deleted", None),
        ("ledger-unmet: R1 \"the incomplete research row\"", None),
        ("targeted-tests-failed", None),
        ("", None),
    ],
)
def test_the_decision_kind_inside_a_wrapper_wins(kind: str, reason: str, inner: str | None) -> None:
    assert hrc.wrapped_kind({"halted": kind, "reason": reason}) == (inner or kind)


def test_only_a_wrapper_reads_its_reason() -> None:
    assert hrc.wrapped_kind({"halted": "executor_error", "reason": "peer-contested: a.py"}) == "executor_error"
