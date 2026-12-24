"""A falsifier not_met naming failing tests is superseded by a green later _testResult."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.win_portability import no_console_creationflags

_NODE = "coordinator_core/tests/test_x.py::test_probe"


def _run(falsifier, test_result, ledger=(), pm_ids=()) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    decl = "let _testResult = null;\n" if test_result is ... else f"let _testResult = {json.dumps(test_result)};\n"
    source = (
        f"let _falsifierResult = {json.dumps(falsifier)};\n"
        f"const _ledger = {{items: {json.dumps(ledger)}}};\n"
        f"const _pmVerbatimIds = {json.dumps(pm_ids)};\n"
        + decl
        + ask_compose._criterion_latest_test_reconcile_js()
        + "\nconst _criterionOpen = !!(_falsifierResult && _falsifierResult.status === 'not_met');\n"
        "console.log(JSON.stringify({ falsifier: _falsifierResult, criterionOpen: _criterionOpen }));\n"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _falsifier(**kw) -> dict:
    base = {
        "status": "not_met", "failing": [_NODE], "reason": "76 scoped tests still fail",
        "clauses": [{"clause": "scoped test passes", "status": "not_met", "observed_ref": _NODE}],
    }
    base.update(kw)
    return base


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize(
    "extra_clause",
    [
        {"clause": "outside dependency", "status": "not_met"},
        {"status": "not_met", "observed_ref": _NODE + "[other]"},
        {"status": "not_met", "observed_ref": "test_x.py::test_probe"},
        {"status": "indeterminate", "observed_ref": "pytest " + _NODE},
        None,
    ],
)
def test_a_later_pass_does_not_reconcile_a_mixed_cause(extra_clause):
    verdict = _falsifier()
    verdict["clauses"].append(extra_clause)
    assert _run(verdict, {"status": "pass"})["falsifier"] == verdict


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("clauses", [None, []])
def test_a_later_pass_does_not_reconcile_without_clauses(clauses):
    verdict = _falsifier(clauses=clauses)
    assert _run(verdict, {"status": "pass"})["falsifier"] == verdict


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("pm_status", ["not_met", "post_commit"])
def test_a_later_pass_preserves_an_unmet_pm_row(pm_status):
    verdict = _falsifier()
    row = {"id": "R1", "status": pm_status, "remaining": [_NODE]}
    assert _run(verdict, {"status": "pass"}, [row], ["R1"])["falsifier"] == verdict


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_later_pass_requires_open_register_rows_to_name_the_same_test():
    verdict = _falsifier()
    row = {"id": "R1", "status": "not_met", "remaining": [_NODE]}
    assert _run(verdict, {"status": "pass"}, [row])["criterionOpen"] is False
    row["remaining"].append("wire the caller")
    assert _run(verdict, {"status": "pass"}, [row])["falsifier"] == verdict
    verdict["register_rows"] = [{"id": "R2", "status": "open"}]
    assert _run(verdict, {"status": "pass"})["falsifier"] == verdict


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("status", ["pass", "pass-with-skips"])
def test_later_green_test_result_makes_the_verdict_met(status):
    out = _run(_falsifier(), {"status": status, "sidecar_path": "t.md"})

    assert out["falsifier"]["status"] == "met"
    assert out["falsifier"]["reconciled_from"] == "not_met"
    assert out["falsifier"]["test_reconciliation"]["original_reason"] == _falsifier()["reason"]
    assert out["falsifier"]["clauses"][0]["status"] == "met"
    assert out["falsifier"]["clauses"][0]["reconciled_from"] == "not_met"
    assert out["criterionOpen"] is False


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("test_result", [{"status": "fail"}, {"status": "error"}, None])
def test_red_or_absent_test_result_keeps_not_met(test_result):
    out = _run(_falsifier(), test_result)

    assert out["falsifier"]["status"] == "not_met"
    assert out["criterionOpen"] is True


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_an_exact_short_test_id_matches_without_guessing_from_the_reason():
    verdict = _falsifier(failing=["test_probe"])
    verdict["clauses"][0]["observed_ref"] = "test_probe"
    assert _run(verdict, {"status": "pass"})["falsifier"]["status"] == "met"
    verdict["clauses"].append({"status": "not_met", "clause": "the release artifact exists"})
    assert _run(verdict, {"status": "pass"})["falsifier"] == verdict


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("row", [None, {"status": "open"}, {"status": "unknown"}, {"status": "post_commit"}])
def test_an_unresolved_register_row_never_counts_as_test_only(row):
    verdict = _falsifier(register_rows=[row])
    assert _run(verdict, {"status": "pass"})["falsifier"] == verdict


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_undeclared_test_result_keeps_not_met():
    assert _run(_falsifier(), ...)["criterionOpen"] is True


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_not_met_without_failing_list_or_not_wired_up_stays_open():
    green = {"status": "pass"}

    assert _run({"status": "not_met"}, green)["criterionOpen"] is True
    assert _run(_falsifier(reason="not wired up: x"), green)["criterionOpen"] is True
