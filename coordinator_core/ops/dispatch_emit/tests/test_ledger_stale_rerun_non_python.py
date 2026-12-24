"""A non-python row with a written or declared test file reruns and stamps tests_ran_at; one with none is refused."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops import test_leg_run
from coordinator_core.ops.dispatch_emit import ledger_stale_rerun, landing_integrity
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_RERUN_RECORD_NAME

RUN = "run-pester01"
PESTER = "coordinator_core/ops/tests/pester/PesterLeg.Tests.ps1"
GREEN = {"status_after": "pass", "status": "pass", "tests_run": 2, "failing": [], "over_budget": False}


def _fake_run(result, calls):
    def run(targets, **kwargs):
        calls.append((list(targets), kwargs))
        return dict(result)
    return run


def _inline_spawn(monkeypatch):
    def spawn(root, run_dir, run_id, py):
        ledger_stale_rerun.main(["--root", str(root), "--run-dir", str(run_dir), "--run-id", run_id, "--writes", *py])
        return True
    monkeypatch.setattr(ledger_stale_rerun, "_spawn_detached", spawn)


def _persisted(tmp_path):
    return json.loads((measured_rev_record_path(tmp_path, RUN).parent / ledger_stale_rerun.RESULT_NAME).read_text("utf-8"))


def test_testable_writes_keeps_python_pester_js_and_declared_only():
    out = ledger_stale_rerun._testable_writes(
        ["a/mod.py", "b\\X.Tests.ps1", "web/app.test.ts", "web/app.ts", "README.md", "run.ps1"], ["c/Y.Tests.ps1", "-k"],
    )
    assert out == ["a/mod.py", "b/X.Tests.ps1", "c/Y.Tests.ps1", "web/app.test.ts"]


def test_a_written_pester_file_runs_through_the_leg_and_is_green(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN, calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, [PESTER])
    assert out["green"] is True and out["tests_run"] == 2
    assert calls[0][0] == [PESTER] and calls[0][1]["touched"] == []
    narrow = measured_rev_record_path(tmp_path, RUN).parent / STALE_RERUN_RECORD_NAME
    assert json.loads(narrow.read_text(encoding="utf-8"))["tests_ran_at"]
    assert landing_integrity.test_leg_record(tmp_path, RUN) in (None, {})


def test_a_declared_test_target_runs_a_row_that_writes_no_test(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ledger_stale_rerun, "_declared_targets", lambda root, run_id: [PESTER])
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN, calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["scripts/deploy.ps1"])
    assert out["green"] is True and calls[0][0] == [PESTER]


@pytest.mark.parametrize("writes", [["README.md"], ["scripts/deploy.ps1"], []])
def test_a_row_with_no_test_file_is_refused_without_claiming_no_python(tmp_path, monkeypatch, writes):
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN, calls))
    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, writes)
    assert out["green"] is False and calls == []
    assert "no python write" not in out["detail"] and out["detail"] == ledger_stale_rerun.NO_TESTABLE_WRITE
    assert ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, writes)["green"] is False
    assert ledger_stale_rerun.wait_for_result(tmp_path, RUN, writes, 0)["unfinished"] is True


def test_a_zero_run_on_a_written_pester_file_is_not_green_and_stamps_nothing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run({**GREEN, "tests_run": 0}, calls))
    _inline_spawn(monkeypatch)
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, [PESTER], wait_s=2.0)
    assert out["green"] is False
    assert "tests_ran_at" not in _persisted(tmp_path)
    assert landing_integrity.test_leg_record(tmp_path, RUN) in (None, {})
    assert not (measured_rev_record_path(tmp_path, RUN).parent / STALE_RERUN_RECORD_NAME).exists()


def test_the_child_stamps_tests_ran_at_for_a_pester_only_row(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(GREEN, calls))
    _inline_spawn(monkeypatch)
    out = ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, [PESTER], wait_s=2.0)
    assert out["green"] is True
    persisted = _persisted(tmp_path)
    assert persisted["tests_ran_at"] and persisted["writes"] == [PESTER]
