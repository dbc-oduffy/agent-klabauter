"""A missing test-leg receipt halts as an engine fault naming the receipt, never as test failures."""

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, halt_remedy_class as hrc, phase_ledger

RECEIPT = "state/warp/run-1/test-leg.json"


def _run_halt(verdict: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to evaluate the emitted halt")
    body = ask_compose._test_verdict_empty_halt_js("state/sizings/x.yaml").replace("TEST_GUARD", "true")
    program = (
        "let _halted = null; const _runId = 'run-1'; const _testRan = () => false; "
        "const _testResult = " + json.dumps(verdict) + "; const _reviewReverify = undefined; "
        "const _selMissingPaths = () => []; const _rvFirst = null; "
        "function f() {\n" + body + "\n}\n"
        "try { f(); } catch (e) { console.log(JSON.stringify({ error: String(e) })); process.exit(0); }\n"
        "console.log(JSON.stringify(_halted));"
    )
    proc = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_receipt_unreadable_halts_as_an_engine_fault_naming_the_receipt():
    halted = _run_halt({"status": "error", "tests_run": 0, "zero_run_cause": "receipt_unreadable", "sidecar_path": RECEIPT})
    assert halted["halted"] == "test_leg_receipt_missing"
    assert RECEIPT in halted["detail"]
    assert "engine fault" in halted["detail"]
    assert "did not pass its tests" not in halted["detail"]
    assert halted["next_action"].startswith("Resume")


def test_other_zero_run_causes_keep_their_kind():
    halted = _run_halt({"status": "error", "tests_run": 0, "zero_run_cause": "something_else", "sidecar_path": RECEIPT})
    assert halted["halted"] == "test_infra_failure"
    assert "did not pass its tests" in halted["detail"]


def test_the_new_kind_is_an_engine_defect_remedy_not_a_red_fix():
    kind = ask_compose.TEST_LEG_RECEIPT_MISSING_HALT
    assert kind == "test_leg_receipt_missing"
    assert hrc.HALT_REMEDY[kind][0] == hrc.MECHANICAL
    assert hrc.HALT_REMEDY[kind][1] != hrc.RED_FIX_REMEDY
    assert hrc.HALT_REMEDY["test_infra_failure"] == (hrc.MECHANICAL, hrc.RED_FIX_REMEDY)
    assert hrc.CAUSE_CLEARED[kind] == "retest-green"
    assert phase_ledger.HALT_PHASE[kind] == "test"
