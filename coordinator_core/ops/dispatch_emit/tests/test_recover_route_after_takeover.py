"""A recorded takeover hands a legacy-owned run's authenticated route to the taker; strangers stay refused."""
import json

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261217T181536-f7b44c"
DEAD, TAKER = "dead-em", "taker-em"


def _route(session):
    return {"version": 1, "session_id": session, "provider": "claude"}


@pytest.fixture
def run(tmp_path, monkeypatch):
    ledger.start(tmp_path, RUN, session_id=DEAD)
    monkeypatch.setattr("coordinator_core.session.liveness.session_live", lambda s: s != DEAD)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.halted_run.fire_live", lambda *a: False)
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda *a: False)
    return tmp_path


def _log_takeover(root, frm, to):
    d = record_dir(root, RUN)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "takeover.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"from_session": frm, "to_session": to, "automatic": True}) + "\n")


def test_recorded_takeover_yields_the_takers_route(run):
    _log_takeover(run, DEAD, TAKER)
    assert ledger.recover_verified_route(run, RUN, _route(TAKER)) == _route(TAKER)
    assert ledger.verified_route(ledger.read_run(ledger.run_dir(run, RUN))) == _route(TAKER)


def test_no_takeover_row_stays_refused(run):
    with pytest.raises(ledger.RoutingUnresolved):
        ledger.recover_verified_route(run, RUN, _route(TAKER))


def test_foreign_caller_stays_refused(run):
    _log_takeover(run, DEAD, TAKER)
    with pytest.raises(ledger.RoutingUnresolved):
        ledger.recover_verified_route(run, RUN, _route("stranger"))


@pytest.fixture
def routed(run):
    """The run's record already carries the dead owner's verified route."""
    ledger.bind_verified_route(run, RUN, _route(DEAD))
    return run


def _bound(root):
    return ledger.verified_route(ledger.read_run(ledger.run_dir(root, RUN)))


def test_recorded_takeover_replaces_the_dead_owners_stale_route(routed):
    _log_takeover(routed, DEAD, TAKER)
    assert ledger.recover_verified_route(routed, RUN, _route(TAKER)) == _route(TAKER)
    assert _bound(routed) == _route(TAKER)
    assert ledger.read_run(ledger.run_dir(routed, RUN))["previous_em_route"] == _route(DEAD)
    assert ledger.recover_verified_route(routed, RUN, _route(TAKER)) == _route(TAKER)


@pytest.mark.parametrize("case", ["no-row", "stranger", "provider", "live-owner", "live-fire"])
def test_a_stale_route_is_kept_when_the_takeover_does_not_hold(routed, monkeypatch, case):
    if case != "no-row":
        _log_takeover(routed, DEAD, TAKER)
    if case == "live-owner":
        monkeypatch.setattr("coordinator_core.session.liveness.session_live", lambda s: True)
    if case == "live-fire":
        monkeypatch.setattr("coordinator_core.ops.dispatch_emit.halted_run.fire_live", lambda *a: True)
    caller = _route("stranger" if case == "stranger" else TAKER)
    if case == "provider":
        caller["provider"] = "codex"
    with pytest.raises(ledger.RoutingUnresolved):
        ledger.recover_verified_route(routed, RUN, caller)
    assert _bound(routed) == _route(DEAD)


@pytest.fixture
def ownerless(tmp_path, monkeypatch):
    """A halted run whose local records were evicted: only its tracked record dir is left, naming no session."""
    d = record_dir(tmp_path, RUN)
    d.mkdir(parents=True)
    (d / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.halted_run.fire_live", lambda *a: False)
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda *a: False)
    return tmp_path


def test_a_run_whose_records_name_no_owner_goes_to_the_authenticated_caller(ownerless):
    assert ledger.recover_verified_route(ownerless, RUN, _route(TAKER)) == _route(TAKER)
    assert ledger.verified_route(ledger.read_run(ledger.run_dir(ownerless, RUN))) == _route(TAKER)


def test_an_ownerless_run_a_live_driver_holds_stays_refused(ownerless, monkeypatch):
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda *a: True)
    with pytest.raises(ledger.RoutingUnresolved, match="live driver"):
        ledger.recover_verified_route(ownerless, RUN, _route(TAKER))


def test_an_ownerless_run_without_an_authenticated_caller_stays_refused(ownerless):
    with pytest.raises(ledger.RoutingUnresolved):
        ledger.recover_verified_route(ownerless, RUN, None)
