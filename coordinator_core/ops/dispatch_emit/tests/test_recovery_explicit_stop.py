"""Explicit stops at recovery publication and at the warm held-queue launch."""

from unittest.mock import Mock

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ask_spool.tests.test_drain_held import Engine
from coordinator_core.ops.dispatch_emit import halted_run, pending_oracle, run_cancel
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_recovery_admission import (
    DELIVERY,
    FAILURES,
    PREDECESSOR,
    SIZING,
    WAITER,
    _event,
    _landed_witness,
    _write_json,
    consumer,
)


STOP_REASONS = {
    "pm-cancelled": "PM cancelled because the goal is no longer sought.",
    "em-exhausted-hypotheses": (
        "Decision: stop recovery. Reason: validation still fails. "
        "Alternatives attempted: a clean replay and a narrower candidate. "
        "Prior PM rulings checked. Route: coordinator:apm. "
        "Question for PM: can the acceptance criterion change?"
    ),
    "em-rejected-approach": (
        "Decision: stop recovery. Reason: the proposed methodology would invalidate the measurement."
    ),
}
STOP_CASES = ("superseded", *STOP_REASONS)


@pytest.fixture
def recovery_repo(consumer, monkeypatch):
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    _write_json(record_dir(consumer, WAITER) / "run.json", {"sizing_rel": SIZING})
    return consumer


def _land_predecessor(repo):
    _write_json(record_dir(repo, PREDECESSOR) / "halted.json", {"status": "landed", "sha": "b" * 40})
    return _event(repo, DELIVERY, _landed_witness(repo, PREDECESSOR))


def _publish(repo, event, prior=FAILURES):
    return pending_oracle.spool_refire(
        repo, WAITER, SIZING, prior + 1, source="stage-wait", prior=prior, queued=True, recovery_event=event,
    )


def _record_stop(repo, ground):
    run = record_dir(repo, WAITER)
    if ground == "superseded":
        successor = "ask-20261203T000000-cccccc"
        _write_json(record_dir(repo, successor) / "run.json", {"sizing_rel": SIZING})
        halted_run.write_halt_marker(run, halted="refusal", sizing_rel=SIZING, marker_only=True)
        evidence = {"kind": halted_run.SUPERSEDED_BY_SUCCESSOR, "successor": successor}
        assert halted_run.mark_superseded(run, halted_run.read_strict(run), evidence)
        marker = halted_run.read_strict(run)
        assert marker["status"] == halted_run.STATUS_SUPERSEDED
        assert marker[halted_run.SUPERSEDED_EVIDENCE_FIELD] == evidence
    else:
        reason = STOP_REASONS[ground]
        result = run_cancel._handler({"run_id": WAITER, "reason": reason}, repo_root=repo)
        assert result["ok"], result
        marker = halted_run.read_strict(run)
        assert marker["halted"] == run_cancel.CANCELLED and marker["reason"] == reason


def _warm_drain(repo, evaluate, fire):
    results = []
    drain.held_tick([repo], lambda root: results.append(drain.run(str(root), evaluate=evaluate, fire=fire)))
    return results


@pytest.mark.parametrize("ground", STOP_CASES)
def test_explicit_stop_blocks_recovery_publication(recovery_repo, ground):
    repo = recovery_repo
    event = _land_predecessor(repo)
    _record_stop(repo, ground)

    assert not _publish(repo, event, prior=1)
    assert record.list_pending(str(repo)) == []


@pytest.mark.parametrize("ground", STOP_CASES)
def test_warm_drain_honors_explicit_stop_recorded_after_enqueue(recovery_repo, ground):
    repo = recovery_repo
    assert _publish(repo, _land_predecessor(repo))
    (sid,) = record.list_pending(str(repo))
    _record_stop(repo, ground)

    fire = Mock(return_value={"fire_id": "fire-1", "state": "running"})
    engine = Engine(repo)
    _warm_drain(repo, engine, fire)
    _warm_drain(repo, engine, fire)

    fire.assert_not_called()
    assert sid not in record.list_pending(str(repo))


def test_warm_drain_rechecks_stop_between_mint_and_launch(recovery_repo):
    repo = recovery_repo
    assert _publish(repo, _land_predecessor(repo))
    (sid,) = record.list_pending(str(repo))
    engine = Engine(repo)
    fire = Mock(return_value={"fire_id": "fire-1", "state": "running"})
    stops_recorded = []

    def mint_and_stop(payload):
        result = engine(payload)
        _record_stop(repo, "pm-cancelled")
        stops_recorded.append(True)
        return result

    _warm_drain(repo, mint_and_stop, fire)
    _warm_drain(repo, mint_and_stop, fire)

    assert engine.calls == 1 and stops_recorded == [True]
    fire.assert_not_called()
    assert record.list_pending(str(repo)) == []
    header, _ = record.read_entry(record.entry_path(str(repo), sid, record.MINTED_SUFFIX))
    assert header.get("recovery_retired") == run_cancel.CANCELLED, header


def test_warm_drain_rechecks_stop_after_persisting_launch_claim(recovery_repo, monkeypatch):
    repo = recovery_repo
    event = _land_predecessor(repo)
    assert _publish(repo, event)
    (sid,) = record.list_pending(str(repo))
    engine = Engine(repo)
    fire = Mock(return_value={"fire_id": "fire-1", "state": "running", "execution_started": True})
    rewrite = drain._rewrite
    claims = []

    def stop_after_claim(path, header, payload):
        rewrite(path, header, payload)
        if header.get("recovery_launch_claim") and not claims:
            persisted, _ = record.read_entry(path)
            claims.append(persisted["recovery_launch_claim"])
            _record_stop(repo, "pm-cancelled")

    monkeypatch.setattr(drain, "_rewrite", stop_after_claim)
    _warm_drain(repo, engine, fire)
    _warm_drain(repo, engine, fire)

    header, _ = record.read_entry(record.entry_path(str(repo), sid, record.MINTED_SUFFIX))
    assert engine.calls == 1 and claims == [header["run_id"]]
    assert halted_run.read_strict(record_dir(repo, WAITER))["halted"] == run_cancel.CANCELLED
    fire.assert_not_called()
    assert header.get("recovery_retired") == run_cancel.CANCELLED, header
    assert not header.get("fired")
    assert not (record_dir(repo, header["run_id"]) / "recovery-launch.jsonl").exists()
    assert not _publish(repo, event)
    assert record.list_pending(str(repo)) == []


@pytest.mark.parametrize("halt_kind", [halted_run.HALT_PARKED, "refusal"], ids=["stage-pause", "recoverable-halt"])
def test_wait_recovers_once_after_verified_clear_beyond_three_failures(recovery_repo, halt_kind):
    repo = recovery_repo
    halted_run.write_halt_marker(
        record_dir(repo, WAITER), halted=halt_kind, sizing_rel=SIZING, marker_only=True,
    )
    if halt_kind == halted_run.HALT_PARKED:
        assert halted_run.read_strict(record_dir(repo, WAITER))["waits_on"] == [PREDECESSOR]
    unverified = _event(repo, DELIVERY, {"kind": "run_landed", "ref": PREDECESSOR, "sha": "b" * 40})
    engine = Engine(repo)
    fire = Mock(return_value={"fire_id": "fire-1", "state": "running"})
    assert not _publish(repo, unverified, prior=1)
    assert not _publish(repo, unverified)
    assert _warm_drain(repo, engine, fire) == []

    event = _land_predecessor(repo)
    assert _publish(repo, event)
    (sid,) = record.list_pending(str(repo))
    (result,) = _warm_drain(repo, engine, fire)
    assert result["minted"] == 1 and result["failed"] == 0
    header, _ = record.read_entry(record.entry_path(str(repo), sid, record.MINTED_SUFFIX))
    assert header.get("fired") == "fire-1", header
    assert not _publish(repo, event, prior=FAILURES + 1)
    _warm_drain(repo, engine, fire)
    assert record.list_pending(str(repo)) == []
    assert engine.calls == 1
    fire.assert_called_once_with(repo, header["run_id"])
