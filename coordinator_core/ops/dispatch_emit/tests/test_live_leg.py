"""classify_live_leg: accepts a restart-plus-measure em_run/needs_slot row, refuses everything else."""

from __future__ import annotations

import dataclasses

import pytest

from coordinator_core.ops.dispatch_emit.live_leg import LIVE_MEASURE_REASON, LiveLeg, classify_live_leg

BODY = "Restart the example-retrieval-repo serve on this tree. Then measure recall with `python bin/measure.py --live`."


def _row(**over):
    row = {"id": "C10", "em_run": True, "body": BODY, "acceptance": "recall >= 0.9"}
    row.update(over)
    return row


def test_reason_constant():
    assert LIVE_MEASURE_REASON == "live-measure"


def test_em_run_row_classifies():
    leg = classify_live_leg(_row())
    assert leg == LiveLeg("C10", "", "python bin/measure.py --live", "recall >= 0.9", None)


def test_needs_slot_row_classifies_with_peak():
    raw = _row(em_run=False, needs_slot=True, leg={"expected_peak_gib": 2})
    leg = classify_live_leg(raw)
    assert leg is not None and leg.peak_mb == 2048


def test_backticked_restart_command_is_taken():
    body = "Run `launchctl kickstart -k rag-daemon` to restart the daemon. Measure with `bin/bench.sh`."
    leg = classify_live_leg(_row(body=body))
    assert leg.restart_command == "launchctl kickstart -k rag-daemon"
    assert leg.measure_command == "bin/bench.sh"


def test_measure_command_in_acceptance():
    leg = classify_live_leg(_row(body="Restart the daemon.", acceptance="Measure latency via `bin/lat.sh`."))
    assert leg is not None and leg.measure_command == "bin/lat.sh"


@pytest.mark.parametrize("em_run", [None, False, "true"])
def test_row_without_em_run_or_needs_slot_refused(em_run):
    raw = _row(em_run=em_run)
    if em_run is None:
        raw.pop("em_run")
    assert classify_live_leg(raw) is None


def test_no_restart_refused():
    assert classify_live_leg(_row(body="Measure recall with `python bin/measure.py`.")) is None


def test_no_backticked_measure_refused():
    assert classify_live_leg(_row(body="Restart the serve, then measure recall by hand.")) is None


def test_non_mapping_and_bad_peak():
    assert classify_live_leg(None) is None
    assert classify_live_leg(_row(leg={"expected_peak_gib": True})).peak_mb is None
    assert classify_live_leg(_row(leg="big")).peak_mb is None


def test_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        classify_live_leg(_row()).row_id = "x"
