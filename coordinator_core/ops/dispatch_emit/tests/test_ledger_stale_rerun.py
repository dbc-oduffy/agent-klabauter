"""Tests for ledger_stale_rerun: a green rerun leaves a leg record the freshness check accepts; a red one leaves none."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core.ops import test_leg_run
from coordinator_core.ops.dispatch_emit import ledger_stale_rerun, landing_integrity
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_TESTS_REASON, stale_tests_refusal

RUN = "run-abc123"
OLD = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)


def _stale_row(tmp_path):
    src = tmp_path / "pkg" / "mod.py"
    src.parent.mkdir(parents=True)
    src.write_text("x = 1\n", encoding="utf-8")
    when = (datetime.now(timezone.utc) - timedelta(minutes=5)).timestamp()
    os.utime(src, (when, when))
    leg = measured_rev_record_path(tmp_path, RUN).parent / landing_integrity.TEST_LEG_RECORD
    leg.parent.mkdir(parents=True, exist_ok=True)
    leg.write_text(json.dumps({"status_after": "pass", "tests_run": 3, "failing": [],
                               "measured_at": OLD.isoformat()}), encoding="utf-8")
    return src, leg


def _fake_run(result, calls=None):
    def run(targets, **kwargs):
        if calls is not None:
            calls.append((targets, kwargs))
        return dict(result)
    return run


GREEN = {"status_after": "pass", "status": "pass", "tests_run": 4, "failing": [], "over_budget": False}


def test_green_rerun_makes_the_stale_row_fresh(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN).startswith(STALE_TESTS_REASON)
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN, calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py", "notes.md"])
    assert out["green"] is True and out["failing"] == []
    assert calls[0][1]["touched"] == ["pkg/mod.py"] and calls[0][1]["run_id"] == RUN
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN) is None
    record = landing_integrity.test_leg_record(tmp_path, RUN)
    assert record["measured_at"] != OLD.isoformat() and record["tests_run"] == 4 and record["tests_ran_at"]
    assert landing_integrity._test_leg_green(tmp_path, RUN)


@pytest.mark.parametrize("result", [
    {**GREEN, "status_after": "fail", "status": "fail", "failing": ["pkg/test_mod.py::test_a"]},
    {**GREEN, "tests_run": 0},
    {**GREEN, "over_budget": True},
    {**GREEN, "failing": ["pkg/test_mod.py::test_a"]},
    {"status_after": "fail", "status": "error", "tests_run": 0, "zero_run_cause": "clone-unavailable"},
])
def test_unmeasured_or_red_rerun_writes_no_green_record(tmp_path, monkeypatch, result):
    _stale_row(tmp_path)
    before = landing_integrity.test_leg_record(tmp_path, RUN)
    monkeypatch.setattr(test_leg_run, "run", _fake_run(result))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is False and out["detail"]
    assert out["failing"] == list(result.get("failing") or [])
    assert landing_integrity.test_leg_record(tmp_path, RUN) == before
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN).startswith(STALE_TESTS_REASON)


def test_non_python_writes_run_nothing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN, calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["README.md"])
    assert out["green"] is False and calls == []


def test_a_crashing_leg_is_not_green(tmp_path, monkeypatch):
    def boom(targets, **kwargs):
        raise RuntimeError("clone exploded")
    monkeypatch.setattr(test_leg_run, "run", boom)
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is False and "clone exploded" in out["detail"]
