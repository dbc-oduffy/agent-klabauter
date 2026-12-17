"""A zero-run test-leg record taken before the run's measured-rev record was written is not a
measurement of the landing tree; one taken at or after it still refuses the landing."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core.ops.dispatch_emit import landing_integrity as li
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

RUN_ID = "run-mr"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def _write(root, leg_at, measured_at, **leg):
    measured = measured_rev_record_path(root, RUN_ID)
    measured.parent.mkdir(parents=True, exist_ok=True)
    measured.write_text("{}", encoding="utf-8")
    os.utime(measured, (measured_at.timestamp(), measured_at.timestamp()))
    record = {"status": "error", "tests_run": 0, "measured_at": leg_at.isoformat(), **leg}
    (measured.parent / li.TEST_LEG_RECORD).write_text(json.dumps(record), encoding="utf-8")
    return measured


def test_leg_before_measured_rev_is_predating(tmp_path) -> None:
    measured = _write(tmp_path, NOW - timedelta(minutes=5), NOW)
    assert ltt.leg_predates_measured_rev({"measured_at": (NOW - timedelta(minutes=5)).isoformat()}, measured)


def test_leg_after_measured_rev_is_not_predating(tmp_path) -> None:
    measured = _write(tmp_path, NOW + timedelta(minutes=5), NOW)
    assert not ltt.leg_predates_measured_rev({"measured_at": (NOW + timedelta(minutes=5)).isoformat()}, measured)


def test_unreadable_measured_record_is_not_predating(tmp_path) -> None:
    assert not ltt.leg_predates_measured_rev({"measured_at": NOW.isoformat()}, tmp_path / "absent.json")


def test_predating_zero_leg_is_dropped_by_the_gate(tmp_path) -> None:
    _write(tmp_path, NOW - timedelta(minutes=5), NOW)
    assert li._zero_test_leg_record(tmp_path, RUN_ID) is None


def test_zero_leg_after_measured_rev_still_refuses(tmp_path) -> None:
    _write(tmp_path, NOW + timedelta(minutes=5), NOW)
    assert li._zero_test_leg_record(tmp_path, RUN_ID) is not None
    findings, check = li.landing_test_gate(tmp_path, {}, RUN_ID)
    assert check == "failed" and "ran 0 tests" in findings[0].detail


@pytest.mark.parametrize("stamp", [None, "not-a-time"])
def test_leg_without_a_readable_time_uses_its_file_mtime_or_stays(tmp_path, stamp) -> None:
    measured = _write(tmp_path, NOW, NOW)
    leg = measured.parent / li.TEST_LEG_RECORD
    leg.write_text(json.dumps({"status": "error", "tests_run": 0, **({"measured_at": stamp} if stamp else {})}), encoding="utf-8")
    os.utime(leg, ((NOW - timedelta(minutes=1)).timestamp(),) * 2)
    expected = stamp is None
    assert (li._zero_test_leg_record(tmp_path, RUN_ID) is None) is expected
