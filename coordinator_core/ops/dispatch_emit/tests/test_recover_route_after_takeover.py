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
