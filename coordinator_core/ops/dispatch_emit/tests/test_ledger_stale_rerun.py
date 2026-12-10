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


def _inline_spawn(monkeypatch, spawned):
    def spawn(root, run_dir, run_id, py):
        spawned.append(list(py))
        ledger_stale_rerun.main(["--root", str(root), "--run-dir", str(run_dir), "--run-id", run_id, "--writes", *py])
        return True
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", spawn)


def test_deferred_rerun_runs_in_the_child_and_makes_the_row_fresh(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    spawned = []
    _inline_spawn(monkeypatch, spawned)
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN))
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=2.0)
    assert out["green"] is True and not out.get("pending") and spawned == [["pkg/mod.py"]]
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN) is None
    again = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    assert again["green"] is True and spawned == [["pkg/mod.py"]]


def test_deferred_red_rerun_is_not_green_and_leaves_the_row_stale(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    _inline_spawn(monkeypatch, [])
    red = {**GREEN, "status_after": "fail", "status": "fail", "failing": ["pkg/test_mod.py::test_a"]}
    monkeypatch.setattr(test_leg_run, "run", _fake_run(red))
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=2.0)
    assert out["green"] is False and out["failing"] == ["pkg/test_mod.py::test_a"]
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN).startswith(STALE_TESTS_REASON)


def test_deferred_rerun_still_running_answers_pending_and_starts_one_child(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    spawned = []
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", lambda *a: spawned.append(a) or True)
    first = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    second = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    assert first["pending"] is True and second["pending"] is True and first["green"] is False
    assert len(spawned) == 1


def test_deferred_result_is_discarded_when_a_write_is_edited_after_it_started(tmp_path, monkeypatch):
    src, _ = _stale_row(tmp_path)
    _inline_spawn(monkeypatch, [])
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN))
    ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=2.0)
    later = (datetime.now(timezone.utc) + timedelta(minutes=1)).timestamp()
    os.utime(src, (later, later))
    assert ledger_stale_rerun._usable_result(tmp_path, RUN, ["pkg/mod.py"]) is None


def test_deferred_non_python_writes_run_nothing(tmp_path, monkeypatch):
    spawned = []
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", lambda *a: spawned.append(a) or True)
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["notes.md"])
    assert out["green"] is False and spawned == []


def test_deferred_unlaunchable_child_is_not_green(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", lambda *a: False)
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    assert out["green"] is False and not out.get("pending")


def test_deferred_dead_child_past_the_ttl_is_replaced_by_a_fresh_one(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    spawned = []
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", lambda *a: spawned.append(a) or True)
    ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    pending = ledger_stale_rerun._state_dir(tmp_path, RUN) / ledger_stale_rerun.PENDING_NAME
    old = datetime.now(timezone.utc) - timedelta(seconds=ledger_stale_rerun.PENDING_TTL_S + 5)
    pending.write_text(json.dumps({"writes": ["pkg/mod.py"], "started_at": old.isoformat()}), encoding="utf-8")
    ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    assert len(spawned) == 2


FOREIGN = {"status_after": "indeterminate", "status": "error", "tests_run": 0, "failing": [],
           "zero_run_cause": "uncommitted-foreign-dependency", "foreign_split": {"peer_path": "pkg/peer.py"}}


def test_foreign_dependency_zero_run_is_green_and_keeps_its_cause(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    monkeypatch.setattr(test_leg_run, "run", _fake_run(FOREIGN))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is True and out["foreign_dependency"] == {"peer_path": "pkg/peer.py"}
    record = landing_integrity.test_leg_record(tmp_path, RUN)
    assert record["zero_run_cause"] == "uncommitted-foreign-dependency" and record["tests_run"] == 0


@pytest.mark.parametrize("result", [
    {**FOREIGN, "zero_run_cause": "pytest-process-error"},
    {**FOREIGN, "foreign_split": {}},
    {**FOREIGN, "failing": ["pkg/test_mod.py::test_a"]},
    {**FOREIGN, "over_budget": True},
])
def test_other_zero_runs_still_refuse(tmp_path, monkeypatch, result):
    _stale_row(tmp_path)
    before = landing_integrity.test_leg_record(tmp_path, RUN)
    monkeypatch.setattr(test_leg_run, "run", _fake_run(result))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is False and "foreign_dependency" not in out
    assert landing_integrity.test_leg_record(tmp_path, RUN) == before


def test_spawn_detached_refused_admission_launches_nothing(tmp_path, monkeypatch):
    import subprocess

    from coordinator_core.bash_guards import _heavy_command_class as hcc
    from coordinator_core.ops.ceremony import detached_spawn as ds

    monkeypatch.setattr(ds, "_resolve_python_exe", lambda: "python")
    monkeypatch.setattr(hcc, "admit_before_spawn", lambda key, peak: hcc.SpawnAdmission(False, "HOLD", key, peak))

    def boom(*a, **kw):
        raise AssertionError("spawned despite a held admission")

    monkeypatch.setattr(subprocess, "Popen", boom)
    assert ledger_stale_rerun._spawn_detached(tmp_path, tmp_path, RUN, ["pkg/mod.py"]) is False


def test_spawn_detached_admitted_registers_the_child_pid(tmp_path, monkeypatch):
    import subprocess

    from coordinator_core.bash_guards import _heavy_command_class as hcc
    from coordinator_core.ops.ceremony import detached_spawn as ds

    registered = []
    monkeypatch.setattr(ds, "_resolve_python_exe", lambda: "python")
    monkeypatch.setattr(hcc, "admit_before_spawn", lambda key, peak: hcc.SpawnAdmission(True, "ADMIT", key, peak))
    monkeypatch.setattr(hcc, "register_spawn", lambda key, peak, pid: registered.append((key, pid)))

    class Child:
        pid = 4242

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: Child())
    assert ledger_stale_rerun._spawn_detached(tmp_path, tmp_path, RUN, ["pkg/mod.py"]) is True
    assert registered == [("ledger-stale-rerun-pytest", 4242)]
