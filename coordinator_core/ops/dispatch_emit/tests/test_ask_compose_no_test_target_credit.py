"""A stage with no declared test target is flagged and credited when its re-verify shows passing tests; zero-run or red evidence still halts."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.skipif(shutil.which("node") is None, reason="node absent"),
]


def _run(reverify: dict, manifest: dict | None = None) -> dict:
    manifest = {"test_targets": []} if manifest is None else manifest
    source = (
        "let _halted = null; let _testRelayFailure = null; const _runId = 'r'; let _reviewReused = false; "
        f"const _codeReviewOwed = true; const _manifest = {json.dumps(manifest)}; "
        f"let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._TESTS_NOT_RUN_JS
        + "\nconsole.log(JSON.stringify({ halted: _halted, rv: _reviewReverify }));\n"
    )
    proc = subprocess.run(
        [shutil.which("node"), "-"], input=source, capture_output=True, text=True, timeout=30,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("status_after", ["not_run", "pass-with-skips", "degraded"])
def test_passing_evidence_with_no_target_is_flagged_and_credited_not_halted(status_after):
    out = _run({"edited": ["a.py"], "status_after": status_after, "tests_run": 16, "failing": []})

    assert out["halted"] is None
    assert out["rv"]["missing_test_target"] is True
    assert "tests_not_run" not in out["rv"]


def test_null_status_after_with_tests_run_is_flagged_as_well_as_credited():
    out = _run({"edited": ["a.py"], "status_after": None, "tests_run": 33})

    assert out["halted"] is None and out["rv"]["missing_test_target"] is True


@pytest.mark.parametrize(
    "reverify",
    [
        {"status_after": "not_run", "tests_run": 0},
        {"status_after": "not_run", "tests_run": None},
        {"status_after": "not_run", "tests_run": 5, "failing": ["t::x"]},
        {"status_after": "pass-with-skips", "tests_run": 5, "failing_ids": ["t::x"]},
        {"status_after": "error", "tests_run": 5},
        {"status_after": None, "tests_run": 0},
    ],
)
def test_zero_run_or_red_evidence_still_halts_tests_not_run(reverify):
    out = _run({"edited": ["a.py"], **reverify})

    assert out["halted"]["halted"] == ask_compose.HALT_TESTS_NOT_RUN
    assert out["rv"]["tests_not_run"] is True
    assert "missing_test_target" not in out["rv"]


def test_a_declared_target_or_explained_gap_is_never_flagged():
    rv = {"status_after": "pass", "tests_run": 4}

    assert "missing_test_target" not in _run(rv, {"test_targets": ["t/test_x.py"]})["rv"]
    assert "missing_test_target" not in _run(rv, {"test_targets": [], "no_test_target": {"reason": "r"}})["rv"]
