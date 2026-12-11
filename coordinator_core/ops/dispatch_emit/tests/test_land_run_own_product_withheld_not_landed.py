"""A landing whose commit carries none of the run's own product (every non-test own path withheld) is
not `committed:true`; a product already at HEAD or a partial land keeps it. Driven through the default
`land_run._handler` with the real `measured_rev` producer."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import RUN2, halted  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_foreign_dirt_in_reach_e2e import (
    LANDING,
    _VERDICT,
    _measure,
)
from coordinator_core.ops.dispatch_emit.tests.test_land_run_met_over_footprint_breach_incident import (
    C3_PATH,
    C4_PATH,
    LANE,
    LANE_TEST,
)
from coordinator_core.ops.dispatch_emit.tests.test_ledger_remaining_leg_footprint_fence import _terminal_with
from coordinator_core.ops.dispatch_emit.tests.test_reverify_measures_landing_tree_e2e import _stage

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PEER = "warp-2026-11-01-peer-holder-abc123"
PRODUCT = [C3_PATH, C4_PATH, LANE]


def _hold_product(monkeypatch, held) -> None:
    """Withhold `held` as never-commit paths: the landing drops them and names the reason."""
    from coordinator_core.ops.ceremony import commit_gates

    real = commit_gates.is_never_commit
    monkeypatch.setattr(commit_gates, "is_never_commit", lambda p, *a, **k: p in held or real(p, *a, **k))


def test_only_the_test_commits_with_every_product_path_withheld(halted, monkeypatch) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _measure(halted)
    _hold_product(monkeypatch, set(PRODUCT))

    out = _terminal_with(halted, token, resume, _VERDICT)

    head = _git(halted, "rev-parse", "HEAD").strip()
    assert out.get("committed") is False, out
    assert out["sha"] is None and out["retry_safe"] is True
    assert out["refused"] == land_run.NOT_LANDED_REFUSED == "land-not-landed"
    assert set(out["unlanded_paths"]) == set(PRODUCT)
    assert out["halt_commit"]["sha"] == head
    assert LANE_TEST in _git(halted, "show", "--name-only", "--format=", head).split()


def test_a_partial_land_stays_committed(halted, monkeypatch) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _measure(halted)
    _hold_product(monkeypatch, {LANE})

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out.get("committed") is True, out
    assert "unlanded_paths" not in out


def test_product_already_at_head_and_only_a_test_landing_stays_committed(halted, monkeypatch) -> None:  # noqa: F811
    resume, token = _stage(halted)
    _measure(halted)
    _git(halted, "add", *PRODUCT)
    _git(halted, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "product landed earlier", "--", *PRODUCT)
    _hold_product(monkeypatch, set(PRODUCT))

    out = _terminal_with(halted, token, resume, _VERDICT)

    assert out.get("committed") is True, out
    assert "unlanded_paths" not in out
