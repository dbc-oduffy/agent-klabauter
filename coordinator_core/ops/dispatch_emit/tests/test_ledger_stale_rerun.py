"""Tests for ledger_stale_rerun: a green rerun leaves its own record the freshness check accepts, a red one leaves
none, and the wider `test-leg.json` is never written."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core.ops import test_leg_run
from coordinator_core.ops.dispatch_emit import ledger_stale_rerun, landing_integrity
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import (
    STALE_RERUN_RECORD_NAME,
    STALE_TESTS_REASON,
    credited_leg_records,
    stale_tests_refusal,
)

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


def _narrow_path(tmp_path, run=RUN):
    return measured_rev_record_path(tmp_path, run).parent / STALE_RERUN_RECORD_NAME


def _narrow(tmp_path, run=RUN):
    path = _narrow_path(tmp_path, run)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def test_green_rerun_makes_the_stale_row_fresh(tmp_path, monkeypatch):
    _, leg = _stale_row(tmp_path)
    wider = leg.read_bytes()
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN).startswith(STALE_TESTS_REASON)
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN, calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py", "notes.md"])
    assert out["green"] is True and out["failing"] == []
    assert calls[0][1]["touched"] == ["pkg/mod.py"] and calls[0][1]["run_id"] == RUN
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN) is None
    record = _narrow(tmp_path)
    assert record["measured_at"] != OLD.isoformat() and record["tests_run"] == 4 and record["tests_ran_at"]
    assert leg.read_bytes() == wider
    assert list(credited_leg_records(tmp_path, RUN)) == [json.loads(wider)]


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
    assert out["failing"] == list(result.get("failing") or ["pytest"])
    assert "exit_code" in out and out["stderr_tail"]
    assert landing_integrity.test_leg_record(tmp_path, RUN) == before
    assert _narrow(tmp_path) is None
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN).startswith(STALE_TESTS_REASON)


def _tier_empty_then_named(calls):
    def run(targets, **kwargs):
        calls.append((targets, kwargs))
        if kwargs.get("touched"):
            return {**GREEN, "tests_run": 0, "zero_run_cause": "empty-selection"}
        return dict(GREEN)
    return run


def test_test_file_edited_after_the_leg_is_rerun_by_name_when_the_touched_leg_collects_nothing(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    test_file = tmp_path / "pkg" / "test_mod.py"
    test_file.write_text("def test_a():\n    pass\n", encoding="utf-8")
    edited = (datetime.now(timezone.utc) - timedelta(minutes=1)).timestamp()
    os.utime(test_file, (edited, edited))
    writes = ["pkg/mod.py", "pkg/test_mod.py"]
    assert stale_tests_refusal(tmp_path, writes, {}, RUN).startswith(STALE_TESTS_REASON)
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _tier_empty_then_named(calls))
    monkeypatch.setattr(test_leg_run, "_run_once", _fake_run(GREEN, calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, writes)
    assert out["green"] is True and out["tests_run"] == 4
    assert calls[-1][0] == ["pkg/test_mod.py"] and not calls[-1][1].get("touched")
    assert stale_tests_refusal(tmp_path, writes, {}, RUN) is None


def test_named_fallback_cannot_stamp_a_green_leg_when_the_mirror_is_skipped(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    before = landing_integrity.test_leg_record(tmp_path, RUN)
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _tier_empty_then_named(calls))
    monkeypatch.setattr(test_leg_run, "_run_once", _fake_run({**GREEN, "own_tree_skipped": "unavailable"}, calls))

    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/test_mod.py"])

    assert out["green"] is False and "run-owned mirror" in out["detail"]
    assert len(calls) == 2
    assert landing_integrity.test_leg_record(tmp_path, RUN) == before
    assert _narrow(tmp_path) is None


def test_zero_tests_with_no_test_file_among_the_writes_stays_refused(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _tier_empty_then_named(calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is False and len(calls) == 1


def test_named_fallback_does_not_start_after_the_rerun_budget_expires(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    before = landing_integrity.test_leg_record(tmp_path, RUN)
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _tier_empty_then_named(calls))
    ticks = iter([0.0, ledger_stale_rerun.RERUN_BUDGET_S])
    monkeypatch.setattr(ledger_stale_rerun.time, "monotonic", lambda: next(ticks))

    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/test_mod.py"])

    assert out["green"] is False and len(calls) == 1
    assert landing_integrity.test_leg_record(tmp_path, RUN) == before
    assert _narrow(tmp_path) is None


def test_non_python_writes_run_nothing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN, calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["README.md"])
    assert out["green"] is False and calls == []
    assert "no python write" not in out["detail"]


def test_a_written_pester_file_runs_where_a_markdown_write_runs_nothing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN, calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/X.Tests.ps1", "README.md"])
    assert out["green"] is True and calls[0][0] == ["pkg/X.Tests.ps1"]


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


def _pending_path(tmp_path):
    return ledger_stale_rerun._state_dir(tmp_path, RUN) / ledger_stale_rerun.PENDING_NAME


def _result(tmp_path):
    return json.loads((ledger_stale_rerun._state_dir(tmp_path, RUN) / ledger_stale_rerun.RESULT_NAME).read_text("utf-8"))


def _write_marker(tmp_path, **fields):
    now = datetime.now(timezone.utc)
    marker = {"writes": ["pkg/mod.py"], "started_at": now.isoformat(),
              "deadline": (now + timedelta(seconds=60)).isoformat(), **fields}
    path = _pending_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(marker), encoding="utf-8")


def _dead_pid():
    import subprocess
    import sys

    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    return proc.pid


def test_the_marker_names_its_owner_start_and_deadline(tmp_path, monkeypatch):
    import subprocess

    from coordinator_core.bash_guards import _heavy_command_class as hcc
    from coordinator_core.ops.ceremony import detached_spawn as ds

    _stale_row(tmp_path)
    monkeypatch.setattr(ds, "_resolve_python_exe", lambda: "python")
    monkeypatch.setattr(hcc, "admit_before_spawn", lambda key, peak: hcc.SpawnAdmission(True, "ADMIT", key, peak))
    monkeypatch.setattr(hcc, "register_spawn", lambda *a: None)

    class Child:
        pid = os.getpid()

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: Child())
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    assert out["pending"] is True
    marker = json.loads(_pending_path(tmp_path).read_text("utf-8"))
    assert marker["owner_pid"] == os.getpid() and marker["owner_started_at"]
    deadline = datetime.fromisoformat(marker["deadline"])
    assert datetime.now(timezone.utc) < deadline <= datetime.now(timezone.utc) + timedelta(seconds=ledger_stale_rerun.PENDING_TTL_S)


def test_a_marker_with_a_dead_owner_is_failed_removed_and_rerun(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    spawned = []
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", lambda *a: spawned.append(a) or True)
    dead = _dead_pid()
    _write_marker(tmp_path, owner_pid=dead, owner_started_at=datetime.now(timezone.utc).isoformat())
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    assert out["green"] is False and not out.get("pending")
    assert f"owner process {dead} is no longer running" in out["detail"]
    record = _result(tmp_path)
    assert record["green"] is False and record["abandoned"] is True and str(dead) in record["detail"]
    assert len(spawned) == 1
    marker = json.loads(_pending_path(tmp_path).read_text("utf-8"))
    assert marker["owner_pid"] != dead


def test_a_marker_past_its_deadline_is_failed_even_with_a_live_owner(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    spawned = []
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", lambda *a: spawned.append(a) or True)
    past = datetime.now(timezone.utc) - timedelta(seconds=5)
    _write_marker(tmp_path, owner_pid=os.getpid(), owner_started_at=None, deadline=past.isoformat())
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    assert out["green"] is False and not out.get("pending") and "deadline" in out["detail"] and "passed" in out["detail"]
    assert _result(tmp_path)["green"] is False and len(spawned) == 1


def test_a_reused_owner_pid_is_an_abandoned_marker(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    spawned = []
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", lambda *a: spawned.append(a) or True)
    long_ago = datetime.now(timezone.utc) - timedelta(days=3650)
    _write_marker(tmp_path, owner_pid=os.getpid(), owner_started_at=long_ago.isoformat())
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    assert "different process" in out["detail"] and len(spawned) == 1


def test_a_live_owner_inside_its_deadline_keeps_its_marker(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    spawned = []
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", lambda *a: spawned.append(a) or True)
    stamp = ledger_stale_rerun._owner_stamp(os.getpid())
    _write_marker(tmp_path, **stamp)
    before = _pending_path(tmp_path).read_text("utf-8")
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=0)
    assert out["pending"] is True and spawned == []
    assert _pending_path(tmp_path).read_text("utf-8") == before


def test_an_unreadable_owner_is_bounded_by_the_deadline_alone(tmp_path, monkeypatch):
    from coordinator_core.ask_spool import record

    _stale_row(tmp_path)
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", lambda *a: True)
    monkeypatch.setattr(record, "pid_state", lambda pid: None)
    _write_marker(tmp_path, owner_pid=999999, owner_started_at=None)
    assert ledger_stale_rerun._abandonment(json.loads(_pending_path(tmp_path).read_text("utf-8"))) is None
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    assert "passed" in ledger_stale_rerun._abandonment({"owner_pid": 999999, "deadline": past})


def test_the_child_writes_counts_and_tests_ran_at_before_removing_the_marker(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    _inline_spawn(monkeypatch, [])
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN))
    ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=2.0)
    record = _result(tmp_path)
    assert record["green"] is True and record["tests_run"] == 4 and record["tests_failed"] == 0 and record["tests_ran_at"]
    assert not _pending_path(tmp_path).exists()


@pytest.mark.parametrize("crash", [RuntimeError("pytest exploded"), KeyboardInterrupt()])
def test_a_crash_mid_rerun_still_writes_the_outcome_before_the_marker_goes(tmp_path, monkeypatch, crash):
    _stale_row(tmp_path)
    _write_marker(tmp_path, **ledger_stale_rerun._owner_stamp(os.getpid()))

    def boom(*a, **kw):
        assert _pending_path(tmp_path).exists()
        raise crash

    monkeypatch.setattr(ledger_stale_rerun, "rerun_stale_tests", boom)
    argv = ["--root", str(tmp_path), "--run-dir", str(tmp_path), "--run-id", RUN, "--writes", "pkg/mod.py"]
    if isinstance(crash, Exception):
        assert ledger_stale_rerun.main(argv) == 0
    else:
        with pytest.raises(KeyboardInterrupt):
            ledger_stale_rerun.main(argv)
    record = _result(tmp_path)
    assert record["green"] is False and type(crash).__name__ in record["error"] and "tests_ran_at" not in record
    assert not _pending_path(tmp_path).exists()


FOREIGN = {"status_after": "indeterminate", "status": "error", "tests_run": 0, "failing": [],
           "zero_run_cause": "uncommitted-foreign-dependency", "foreign_split": {"peer_path": "pkg/peer.py"}}


def test_foreign_dependency_zero_run_is_green_and_keeps_its_cause(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    monkeypatch.setattr(test_leg_run, "run", _fake_run(FOREIGN))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is True and out["foreign_dependency"] == {"peer_path": "pkg/peer.py"}
    record = _narrow(tmp_path)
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
    assert _narrow(tmp_path) is None


PROCESS_ERROR = {"status_after": "indeterminate", "status": "error", "tests_run": 0, "failing": [],
                 "zero_run_cause": "pytest-process-error", "over_budget": False}


def _sequenced_run(results, calls):
    queue = list(results)

    def run(targets, **kwargs):
        calls.append(kwargs)
        return dict(queue.pop(0))
    return run


def test_process_error_twice_is_marked_process_error_within_one_budget(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    before = landing_integrity.test_leg_record(tmp_path, RUN)
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _sequenced_run([PROCESS_ERROR, PROCESS_ERROR], calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is False and out["process_error"] is True
    assert out["zero_run_cause"] == "pytest-process-error"
    assert len(calls) == 2
    assert calls[0]["budget_s"] == ledger_stale_rerun.RERUN_BUDGET_S
    assert calls[1]["budget_s"] <= ledger_stale_rerun.RERUN_BUDGET_S
    assert landing_integrity.test_leg_record(tmp_path, RUN) == before
    assert _narrow(tmp_path) is None


def test_process_error_then_green_writes_the_leg_record(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _sequenced_run([PROCESS_ERROR, GREEN], calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is True and "process_error" not in out and len(calls) == 2
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN) is None


@pytest.mark.parametrize("cause", ["collection-failure", "empty-selection"])
def test_collection_and_empty_zero_runs_are_not_retried_or_marked(tmp_path, monkeypatch, cause):
    _stale_row(tmp_path)
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _sequenced_run([{**PROCESS_ERROR, "zero_run_cause": cause}], calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is False and "process_error" not in out and len(calls) == 1


RED_WITH_DETAIL = {
    "status_after": "fail", "status": "fail", "tests_run": 2, "failing": ["pkg/test_mod.py::test_a"],
    "failing_detail": [{"node_id": "pkg/test_mod.py::test_a", "message": "assert 1 == 2"}],
    "pytest_exit_code": 1,
    "pytest_phases": [{"exit_code": 1, "stderr": "boom on stderr", "stdout": "some stdout"}],
}


def test_a_red_rerun_carries_exit_code_stderr_tail_and_failing_ids(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    monkeypatch.setattr(test_leg_run, "run", _fake_run(RED_WITH_DETAIL))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["exit_code"] == 1 and out["stderr_tail"] == "boom on stderr"
    assert out["failing"] == ["pkg/test_mod.py::test_a"] and out["tests_failed"] == 1


def test_a_process_error_carries_the_last_attempts_detail_and_bounds_the_tail(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    first = {**PROCESS_ERROR, "pytest_exit_code": 3, "pytest_phases": [{"exit_code": 3, "stderr": "first"}]}
    last = {**PROCESS_ERROR, "pytest_phases": [{"exit_code": 4, "stderr": "x" * 5000 + "LAST"}]}
    monkeypatch.setattr(test_leg_run, "run", _sequenced_run([first, last], []))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["process_error"] is True and out["exit_code"] == 4
    assert out["stderr_tail"].endswith("LAST") and len(out["stderr_tail"]) == ledger_stale_rerun.STDERR_TAIL_CHARS
    assert out["failing"] == ["pytest"]


def test_failing_ids_fall_back_to_failing_detail_node_ids():
    detail = ledger_stale_rerun._failure_detail({
        "failing": [], "failing_detail": [{"node_id": "pkg/test_x.py", "message": "ImportError"}], "pytest_exit_code": 2,
    })
    assert detail == {"exit_code": 2, "stderr_tail": "ImportError", "failing": ["pkg/test_x.py"]}


def test_a_crashing_leg_and_non_python_refusals_carry_null_exit_code_and_text(tmp_path, monkeypatch):
    def boom(targets, **kwargs):
        raise RuntimeError("clone exploded")
    monkeypatch.setattr(test_leg_run, "run", boom)
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["exit_code"] is None and "clone exploded" in out["stderr_tail"]
    none = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["README.md"])
    assert none["exit_code"] is None and none["stderr_tail"]


def test_the_deferred_result_carries_the_failure_detail(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    monkeypatch.setattr(test_leg_run, "run", _fake_run(RED_WITH_DETAIL))
    _inline_spawn(monkeypatch, [])
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=2.0)
    assert out["green"] is False and out["exit_code"] == 1 and out["stderr_tail"] == "boom on stderr"
    assert out["failing"] == ["pkg/test_mod.py::test_a"]
    persisted = json.loads((measured_rev_record_path(tmp_path, RUN).parent / ledger_stale_rerun.RESULT_NAME).read_text("utf-8"))
    assert persisted["exit_code"] == 1 and persisted["stderr_tail"] == "boom on stderr"


def test_the_deferred_result_carries_process_error(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    monkeypatch.setattr(test_leg_run, "run", _sequenced_run([PROCESS_ERROR, PROCESS_ERROR], []))
    _inline_spawn(monkeypatch, [])
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=2.0)
    assert out["green"] is False and out["process_error"] is True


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

    popen_args = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: popen_args.append(a) or Child())
    assert ledger_stale_rerun._spawn_detached(tmp_path, tmp_path, RUN, ["pkg/mod.py"]) is True
    assert registered == [("ledger-stale-rerun-pytest", 4242)]
    assert popen_args[0][0][:3] == ["python", "-P", "-m"]


def test_the_pending_reply_key_and_wait_bound_are_the_shared_literals():
    assert ledger_stale_rerun.PENDING_REPLY_KEY == "stale_rerun_pending"
    assert ledger_stale_rerun.STALE_RERUN_MAX_WAITS == 2


def _wait_argv(tmp_path, *extra):
    return ["--wait", "--root", str(tmp_path), "--run-id", RUN, "--writes", "pkg/mod.py", *extra]


def _finished(tmp_path, monkeypatch, result):
    _stale_row(tmp_path)
    _inline_spawn(monkeypatch, [])
    monkeypatch.setattr(test_leg_run, "run", _fake_run(result))
    ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, ["pkg/mod.py"], wait_s=2.0)


def test_wait_exits_0_on_a_green_finished_result(tmp_path, monkeypatch, capsys):
    _finished(tmp_path, monkeypatch, GREEN)
    assert ledger_stale_rerun.main(_wait_argv(tmp_path, "--timeout-s", "2")) == 0
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["green"] is True and not printed.get("unfinished")


def test_wait_exits_1_on_a_red_finished_result(tmp_path, monkeypatch, capsys):
    red = {**GREEN, "status_after": "fail", "status": "fail", "failing": ["pkg/test_mod.py::test_a"]}
    _finished(tmp_path, monkeypatch, red)
    assert ledger_stale_rerun.main(_wait_argv(tmp_path, "--timeout-s", "2")) == 1
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["green"] is False and printed["failing"] == ["pkg/test_mod.py::test_a"]


def test_wait_returns_the_result_a_running_child_leaves_while_it_polls(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    _write_marker(tmp_path)
    monkeypatch.setattr(ledger_stale_rerun, "WAIT_POLL_S", 0.01)
    real_sleep = ledger_stale_rerun.time.sleep
    ticks = []

    def sleep(seconds):
        ticks.append(seconds)
        if len(ticks) == 2:
            _inline_spawn(monkeypatch, [])
            monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN))
            ledger_stale_rerun.main(["--root", str(tmp_path), "--run-dir", str(tmp_path), "--run-id", RUN, "--writes", "pkg/mod.py"])
        real_sleep(0)

    monkeypatch.setattr(ledger_stale_rerun.time, "sleep", sleep)
    out = ledger_stale_rerun.wait_for_result(tmp_path, RUN, ["pkg/mod.py"], timeout_s=30)
    assert out["green"] is True and len(ticks) >= 2


def test_wait_exits_2_when_the_owner_is_dead(tmp_path, capsys):
    _stale_row(tmp_path)
    _write_marker(tmp_path, owner_pid=_dead_pid(), owner_started_at=datetime.now(timezone.utc).isoformat())
    assert ledger_stale_rerun.main(_wait_argv(tmp_path, "--timeout-s", "5")) == 2
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["green"] is False and printed["unfinished"] is True and "no longer running" in printed["detail"]


def test_wait_exits_2_when_the_marker_deadline_has_passed(tmp_path, capsys):
    _stale_row(tmp_path)
    past = datetime.now(timezone.utc) - timedelta(seconds=5)
    _write_marker(tmp_path, deadline=past.isoformat())
    assert ledger_stale_rerun.main(_wait_argv(tmp_path, "--timeout-s", "5")) == 2
    assert "deadline" in json.loads(capsys.readouterr().out.strip().splitlines()[-1])["detail"]


def test_wait_exits_2_when_no_marker_and_no_result_remain(tmp_path, capsys):
    _stale_row(tmp_path)
    assert ledger_stale_rerun.main(_wait_argv(tmp_path, "--timeout-s", "5")) == 2
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["unfinished"] is True


def test_wait_exits_2_when_the_live_rerun_outlasts_the_timeout(tmp_path, monkeypatch, capsys):
    _stale_row(tmp_path)
    _write_marker(tmp_path)
    monkeypatch.setattr(ledger_stale_rerun, "WAIT_POLL_S", 0.01)
    assert ledger_stale_rerun.main(_wait_argv(tmp_path, "--timeout-s", "0.05")) == 2
    assert "did not finish" in json.loads(capsys.readouterr().out.strip().splitlines()[-1])["detail"]


def test_wait_ignores_a_result_a_later_edit_invalidated(tmp_path, monkeypatch):
    _finished(tmp_path, monkeypatch, GREEN)
    src = tmp_path / "pkg" / "mod.py"
    later = (datetime.now(timezone.utc) + timedelta(minutes=1)).timestamp()
    os.utime(src, (later, later))
    out = ledger_stale_rerun.wait_for_result(tmp_path, RUN, ["pkg/mod.py"], timeout_s=1)
    assert out["green"] is False and out["unfinished"] is True


def test_run_dir_stays_required_without_wait(tmp_path):
    with pytest.raises(SystemExit):
        ledger_stale_rerun.main(["--root", str(tmp_path), "--run-id", RUN, "--writes", "pkg/mod.py"])


RED_AT_BASE = "tests/acl/test_read_surface_completeness.py::test_container_open_primitive_sites_are_all_classified"


def test_a_rerun_red_only_at_base_is_green_and_names_the_excused_nodes(tmp_path, monkeypatch):
    _stale_row(tmp_path)
    result = {**GREEN, "status_after": "fail", "status": "fail", "failing": [RED_AT_BASE], "pre_existing": [RED_AT_BASE]}
    monkeypatch.setattr(test_leg_run, "run", _fake_run(result))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is True and out["failing"] == []
    assert _narrow(tmp_path)["excused_red_at_base"] == [RED_AT_BASE]
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN) is None


@pytest.mark.parametrize("extra", [
    {"failing": [RED_AT_BASE, "pkg/test_mod.py::test_a"]},
    {"run_caused": [RED_AT_BASE]},
    {"unverified_at_base": [RED_AT_BASE]},
    {"incomplete_evidence": "revision_mismatch"},
    {"tests_run": 0},
])
def test_a_red_the_run_may_have_caused_is_not_excused(tmp_path, monkeypatch, extra):
    _stale_row(tmp_path)
    result = {**GREEN, "status_after": "fail", "status": "fail", "failing": [RED_AT_BASE], "pre_existing": [RED_AT_BASE], **extra}
    monkeypatch.setattr(test_leg_run, "run", _fake_run(result))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is False
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN).startswith(STALE_TESTS_REASON)


WIDE = "pkg/test_other.py::test_wide"
WIDER_RED = {"status_after": "fail", "status": "fail", "tests_run": 9, "tests_failed": 1, "failing": [WIDE]}
LEAK = {**WIDER_RED, "tests_failed": 0, "failing_detail": [{"node_id": WIDE, "message": "managed-temp leak: d/x"}]}


def _green_rerun(tmp_path, monkeypatch, run=RUN):
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, run, ["pkg/mod.py"])
    assert out["green"] is True
    return out


def test_a_green_rerun_creates_no_wider_record_when_the_run_had_none(tmp_path, monkeypatch):
    _, leg = _stale_row(tmp_path)
    leg.unlink()
    _green_rerun(tmp_path, monkeypatch)
    assert not leg.exists() and _narrow(tmp_path)
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN) is None


@pytest.mark.parametrize("wider", [
    WIDER_RED,
    {"status_after": "fail", "status": "error", "tests_run": 0},
    {**WIDER_RED, "pre_existing": ["pkg/test_other.py::test_else"]},
    {**WIDER_RED, "pre_existing": [WIDE], "unverified_at_base": [WIDE]},
])
def test_a_green_rerun_does_not_override_a_red_wider_record(tmp_path, monkeypatch, wider):
    _, leg = _stale_row(tmp_path)
    leg.write_text(json.dumps({**wider, "measured_at": OLD.isoformat()}), encoding="utf-8")
    before = leg.read_bytes()
    _green_rerun(tmp_path, monkeypatch)
    assert leg.read_bytes() == before and _narrow(tmp_path)
    reason = stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN)
    assert reason.startswith(STALE_TESTS_REASON)
    assert "wider test record is red" in reason and "measure the wider test leg again" in reason
    assert not wider.get("failing") or WIDE in reason


@pytest.mark.parametrize("wider", [{**WIDER_RED, "pre_existing": [WIDE]}, LEAK])
def test_a_non_gating_wider_red_still_lets_the_narrow_green_stand(tmp_path, monkeypatch, wider):
    _, leg = _stale_row(tmp_path)
    leg.write_text(json.dumps({**wider, "measured_at": OLD.isoformat()}), encoding="utf-8")
    _green_rerun(tmp_path, monkeypatch)
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN) is None


@pytest.mark.parametrize("fault, fresh", [
    ({}, True),
    ({"over_budget": True}, False),
    ({"incomplete_evidence": True}, False),
    ({"status_after": "error"}, False),
    ({"tests_run": 0}, False),
])
def test_a_wider_red_of_only_designed_red_nodes_does_not_block(tmp_path, monkeypatch, fault, fresh):
    _, leg = _stale_row(tmp_path)
    (tmp_path / "pkg" / "test_other.py").write_text(
        "import pytest\n\n\n@pytest.mark.designed_red\ndef test_wide():\n    assert False\n", encoding="utf-8")
    leg.write_text(json.dumps({**WIDER_RED, **fault, "measured_at": OLD.isoformat()}), encoding="utf-8")
    _green_rerun(tmp_path, monkeypatch)
    assert (stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN) is None) is fresh


@pytest.mark.parametrize("wider, fresh", [({**GREEN, "measured_at": OLD.isoformat()}, True), (WIDER_RED, False)])
def test_a_resumed_run_is_judged_by_the_ancestor_wider_record(tmp_path, monkeypatch, wider, fresh):
    _, leg = _stale_row(tmp_path)
    leg.write_text(json.dumps(wider), encoding="utf-8")
    child = "run-child1"
    child_dir = measured_rev_record_path(tmp_path, child).parent
    child_dir.mkdir(parents=True)
    (child_dir / "run.json").write_text(json.dumps({"resumed_from": RUN}), encoding="utf-8")
    _green_rerun(tmp_path, monkeypatch, child)
    assert _narrow(tmp_path, child) and not (child_dir / "test-leg.json").exists()
    assert (stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, child) is None) is fresh


def test_an_older_narrow_record_does_not_vouch_for_a_later_edit(tmp_path, monkeypatch):
    src, _ = _stale_row(tmp_path)
    _green_rerun(tmp_path, monkeypatch)
    src.write_text("x = 2\n", encoding="utf-8")
    later = (datetime.now(timezone.utc) + timedelta(minutes=1)).timestamp()
    os.utime(src, (later, later))
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN).startswith(STALE_TESTS_REASON)


def test_a_green_rerun_that_ran_no_test_for_a_peers_file_makes_the_row_fresh(tmp_path, monkeypatch):
    _, leg = _stale_row(tmp_path)
    wider = leg.read_bytes()
    monkeypatch.setattr(ledger_stale_rerun, "_foreign_dependency", lambda result: {"peer_path": "peer.py"})
    monkeypatch.setattr(test_leg_run, "run", _fake_run({**GREEN, "tests_run": 0}))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py"])
    assert out["green"] is True and leg.read_bytes() == wider
    assert stale_tests_refusal(tmp_path, ["pkg/mod.py"], {}, RUN) is None
