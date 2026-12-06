"""land_run lands an unverified overlay when every claimant waits on this run; red, live, own-red and unattributed still refuse."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_cycle, halted_run
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import RUN2, halted  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import (
    _dirty_land_head,
    _no_spawn,
)
from coordinator_core.ops.dispatch_emit.tests.test_land_run_foreign_dirt_in_reach_e2e import FIXTURE

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

PEER = "peer-aaaaaa"


def _claimed_by(monkeypatch, holder):
    real = land_run._split_reach_dirt

    def split(root, reach_dirt, *a, **k):
        refusing, foreign = real(root, reach_dirt, *a, **k)
        return {}, {**foreign, **{p: holder for p in reach_dirt}}

    monkeypatch.setattr(land_run, "_split_reach_dirt", split)


def _cycles(monkeypatch, calls, answer):
    def fake(root, needer, owner):
        calls.append((needer, owner))
        return (needer, owner) if answer(owner) else None

    monkeypatch.setattr(co_tenant_cycle, "cycle_through", fake)


def _delta(root, run_id, paths):
    rd = record_dir(root, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / WITHHELD_OWN_DELTA_FILE).write_text(
        json.dumps({"paths": {p: {"blob": "b" * 40} for p in paths}}), encoding="utf-8",
    )


def _halt_peer(root, run_id, *, kind="co_tenant_wait", reason=None, delta=()):
    """Seed `run_id` as production leaves a halted run: the halt marker and its withheld-own-delta record."""
    halted_run.write_halt_marker(record_dir(root, run_id), halted=kind, sizing_rel=None, reason=reason, marker_only=True)
    if delta:
        _delta(root, run_id, delta)


def test_an_unverified_overlay_lands_with_a_trailer_when_the_claimant_waits_on_this_run(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)
    _claimed_by(monkeypatch, PEER)
    _halt_peer(halted, PEER)
    calls: list = []
    _cycles(monkeypatch, calls, lambda n: True)

    _, _, result = _dirty_land_head(halted, "inconclusive")

    assert result["committed"] is True, result
    assert result.get("refused") is None, result
    assert calls == [(RUN2, PEER)], calls
    assert f"mutual wait with {PEER}" in result["clean_overlay_verify"]["advisory"]


def test_an_unverified_overlay_still_refuses_when_a_claimant_does_not_wait_on_this_run(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)
    _claimed_by(monkeypatch, "peer-aaaaaa, peer-bbbbbb")
    _halt_peer(halted, "peer-aaaaaa")
    _halt_peer(halted, "peer-bbbbbb")
    calls: list = []
    _cycles(monkeypatch, calls, lambda n: n == "peer-aaaaaa")

    _, _, result = _dirty_land_head(halted, "inconclusive")

    assert result["committed"] is False
    assert result["refused"] == "verify-overlay-unverified", result
    assert [c[1] for c in calls] == ["peer-aaaaaa", "peer-bbbbbb"], calls


def test_a_halted_claimant_whose_recorded_delta_shares_a_path_with_this_run_waits_without_a_cycle(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)
    _claimed_by(monkeypatch, PEER)
    _halt_peer(halted, PEER, delta=[FIXTURE])
    _delta(halted, RUN2, [FIXTURE])
    calls: list = []
    _cycles(monkeypatch, calls, lambda n: False)

    _, _, result = _dirty_land_head(halted, "inconclusive")

    assert result["committed"] is True, result
    assert calls == [], calls
    assert f"mutual wait with {PEER}" in result["clean_overlay_verify"]["advisory"]


def test_a_live_claimant_with_no_halted_marker_keeps_the_refusal(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)
    _claimed_by(monkeypatch, PEER)
    calls: list = []
    _cycles(monkeypatch, calls, lambda n: True)

    _, _, result = _dirty_land_head(halted, "inconclusive")

    assert result["committed"] is False
    assert result["refused"] == "verify-overlay-unverified", result


def test_a_claimant_halted_on_its_own_red_tests_keeps_the_refusal(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)
    _claimed_by(monkeypatch, PEER)
    _halt_peer(halted, PEER, kind="ledger-check", reason="tests failed: test_x red", delta=[FIXTURE])
    _delta(halted, RUN2, [FIXTURE])
    _cycles(monkeypatch, [], lambda n: True)

    _, _, result = _dirty_land_head(halted, "inconclusive")

    assert result["committed"] is False
    assert result["refused"] == "verify-overlay-unverified", result


def test_a_claimant_halted_by_the_unverified_land_refusal_waits_on_this_run(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)
    _claimed_by(monkeypatch, PEER)
    _halt_peer(halted, PEER, kind="commit", reason="landing refused [verify-overlay-unverified]", delta=[FIXTURE])
    _delta(halted, RUN2, [FIXTURE])
    _cycles(monkeypatch, [], lambda n: False)

    _, _, result = _dirty_land_head(halted, "inconclusive")

    assert result["committed"] is True, result


def test_a_red_overlay_still_refuses_even_on_a_wait_cycle(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)
    _claimed_by(monkeypatch, PEER)
    _halt_peer(halted, PEER)
    _cycles(monkeypatch, [], lambda n: True)

    _, _, result = _dirty_land_head(halted, "red")

    assert result["committed"] is False
    assert result["refused"] == "verify-overlay-red", result


def test_an_unattributed_holder_has_no_run_to_cycle_with_and_keeps_the_refusal(halted, monkeypatch):  # noqa: F811
    _no_spawn(monkeypatch)
    calls: list = []
    _cycles(monkeypatch, calls, lambda n: True)

    _, _, result = _dirty_land_head(halted, "inconclusive")

    assert result["refused"] == "verify-overlay-unverified", result
    assert calls == []
    assert FIXTURE in result["reach_dirt_foreign"]
