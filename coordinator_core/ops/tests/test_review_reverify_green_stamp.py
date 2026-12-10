"""review.reverify stamps `tests_ran_at` on a clean run whose tests ran, and on nothing red or empty."""

from __future__ import annotations

import pytest

from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops.tests.test_review_reverify_base_measured import (  # noqa: F401
    FAILING,
    SIDECARS,
    world,
)
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import TESTS_RAN_AT_KEY


def _handle(root, **kw):
    params = {"base": "abc1234", "slice_prefix": "prep-base", "session_id": "sess-base", **kw}
    return rr._handler(params, root)


def _stub(monkeypatch, *, measured=(set(), set(), None), rerun=()):
    monkeypatch.setattr(rr, "_measure_at_base", lambda *a, **k: measured)
    monkeypatch.setattr(rr, "_rerun_alone", lambda *a, **k: list(rerun))


def test_a_clean_measured_green_run_is_stamped(world, monkeypatch) -> None:
    _stub(monkeypatch, measured=(set(), set(FAILING), None), rerun=FAILING)
    out = _handle(world, failing=FAILING, sidecars=SIDECARS)
    assert out["error"] is None and out[TESTS_RAN_AT_KEY]


def test_an_all_pre_existing_run_that_executed_no_test_is_not_stamped(world, monkeypatch) -> None:
    _stub(monkeypatch)
    out = _handle(world, failing=FAILING, failing_at_base=FAILING, sidecars=SIDECARS)
    assert out["error"] is None
    assert out["pre_existing"] == FAILING and out["reverted"] == [] and out["unattributed"] == []
    assert TESTS_RAN_AT_KEY not in out


def test_a_run_that_executed_no_test_is_not_stamped(world, monkeypatch) -> None:
    _stub(monkeypatch)
    out = _handle(world, failing=[], sidecars=SIDECARS)
    assert out["error"] is None and TESTS_RAN_AT_KEY not in out


def test_a_red_that_stays_red_is_not_stamped_by_the_green_arm(world, monkeypatch) -> None:
    _stub(monkeypatch)
    out = _handle(world, failing=FAILING, sidecars=SIDECARS)
    assert out["error"] is None
    assert (out["reverted"] or out["unattributed"] or out["owned_red"]) and TESTS_RAN_AT_KEY not in out


def test_an_errored_run_is_not_stamped(world, monkeypatch) -> None:
    _stub(monkeypatch, measured=(set(), set(FAILING), None), rerun=FAILING)
    out = _handle(world, failing=FAILING, slice_prefix="no-such-prefix")
    assert out["error"] and TESTS_RAN_AT_KEY not in out
