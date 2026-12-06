"""A review blocked only by failing tests is a mechanical red-fix halt; any other review block stays a decision."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc


def _halted(*ids: str, **extra) -> dict:
    return {"halted": "review_blocked", "blocking_items": [{"id": i, "remaining": "failing"} for i in ids], **extra}


def test_failing_test_sub_kind_is_mechanical_red_fix() -> None:
    assert hrc.HALT_REMEDY["review_blocked-failing_test"] == (hrc.MECHANICAL, hrc.RED_FIX_REMEDY)
    assert hrc.is_mechanical("review_blocked-failing_test")
    assert not hrc.is_irreversible("review_blocked-failing_test")


def test_every_blocking_item_a_test_id_picks_the_failing_test_kind() -> None:
    halted = _halted(
        "coordinator/tests/test_agent_return_payload_contract.py::test_verbatim_relay_agents_resolve_no_line_cap",
        "coordinator/tests/test_x.py::TestY::test_z[a-b]",
        "coordinator/hooks/tests/foo.test.js",
    )
    kind = hrc.review_blocked_kind(halted)
    assert kind == "review_blocked-failing_test"
    assert hrc.is_mechanical(kind)


def test_a_non_test_finding_keeps_the_decision_kind() -> None:
    for halted in (
        _halted("slice:g0"),
        _halted("coordinator/tests/test_a.py::test_b", "slice:g0"),
        {"halted": "review_blocked", "unapplied_findings": 2},
        {"halted": "review_blocked", "blocking_items": []},
    ):
        kind = hrc.review_blocked_kind(halted)
        assert kind == "review_blocked"
        assert not hrc.is_mechanical(kind)


def test_bare_review_blocked_stays_decision_and_irreversible() -> None:
    assert hrc.HALT_REMEDY["review_blocked"] == (hrc.DECISION, None)
    assert hrc.is_irreversible("review_blocked")


def test_a_failing_test_review_block_runs_the_remedy_not_the_halt() -> None:
    kind = hrc.review_blocked_kind(_halted("a/test_b.py::test_c"))
    assert hrc.remedy_or_halt(kind, lambda n: ("remedy", n), lambda f: ("halt", f)) == ("remedy", 1)
    with pytest.raises(ValueError):
        hrc.remedy_or_halt("review_blocked", lambda n: n, lambda f: f)
