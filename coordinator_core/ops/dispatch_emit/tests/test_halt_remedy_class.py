"""Each UE-retrieval halt kind classifies in halt_remedy_class and validates in the vendored wake-digest schema."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc
from coordinator_core.ops.dispatch_emit import wake_digest as wd

UE_KINDS = (
    "ue_retrieval_missing",
    "ue_retrieval_check_failed",
    "example_retrieval_repo_outage_reported",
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
        "halted": kind, "cause": kind, "friction_count": 1, "reports": ["example-retrieval-repo is down"],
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
        ("co_tenant_wait", "co-tenant-gone"),
        ("co_tenant_dependency", "co-tenant-gone"),
        ("uncommitted_foreign_dependency", "co-tenant-gone"),
    ),
)
def test_a_wait_or_failing_test_kind_is_mechanical_with_a_cause_predicate(kind: str, predicate: str) -> None:
    assert hrc.is_mechanical(kind)
    assert not hrc.is_irreversible(kind)
    assert hrc.CAUSE_CLEARED[kind] == predicate


def test_cause_cleared_maps_only_registered_kinds_to_known_predicates() -> None:
    assert set(hrc.CAUSE_CLEARED.values()) == {
        "head-moved", "co-tenant-gone", "retest-green", "usage-window-reset", "human-answer-recorded",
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


def test_an_unregistered_kind_is_still_refused_by_the_schema() -> None:
    assert wd.validate_doe_digest(_digest(halted_by=_halted_by("ue_invented_kind"))) != []
    assert wd.validate_doe_digest(_digest(halted_by=_halted_by(UE_KINDS[0], invented=1))) != []
