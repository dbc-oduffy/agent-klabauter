"""A host test leg that refuses the run base is named in the halt, for the verify leg and for the re-verify leg."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.workflow_fire.headless import RunBaseMismatch
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.skipif(shutil.which("node") is None, reason="node absent"),
]

_SCRIPT_BASE, _MANIFEST_HEAD = "a" * 40, "b" * 40
_REFUSAL = f"RunBaseMismatch: {RunBaseMismatch(_SCRIPT_BASE, [_MANIFEST_HEAD])}"
_NO_VERDICT = "the test leg returned no verdict (empty sidecar or not_run); the run did not pass its tests"

_PROGRAM = """
let _halted = null, _runId = 'r', _testResult = null, _verifyTest = null, _verifyTestThrew = null;
const _errLimitText = () => null, _testRelayRecord = () => false, log = () => {};
const _reviewReverify = __REVERIFY__;
const _testRan = () => __RAN__;
const _selMissingPaths = __MISSING__;
(async () => {
  const _threw = __THREW__;
  if (_threw !== null) { try { throw new Error(_threw); } __CATCH__ }
  _testResult = _verifyTest;
__HALT__
  console.log(JSON.stringify(_halted));
})();
"""


def _halt(*, threw=None, reverify=None) -> dict:
    program = _PROGRAM
    for key, value in {
        "__REVERIFY__": json.dumps(reverify),
        "__RAN__": ask_compose._TEST_RAN_JS,
        "__MISSING__": ask_compose._SELECTED_MISSING_PATHS_JS,
        "__THREW__": json.dumps(threw),
        "__CATCH__": ask_compose._verify_tests_catch_js(),
        "__HALT__": ask_compose._test_verdict_empty_halt_js("state/sizings/x.yaml").replace("TEST_GUARD", "true"),
    }.items():
        program = program.replace(key, value)
    proc = subprocess.run(
        [shutil.which("node"), "-"], input=program, capture_output=True, text=True,
        creationflags=no_console_creationflags().get("creationflags", 0),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize(
    "refused",
    [
        {"threw": _REFUSAL},
        {"reverify": {"tests_run": 0, "status_before": "indeterminate",
                      "reverify_error": f"host reverify test leg failed: {_REFUSAL}"}},
    ],
    ids=["verify", "reverify"],
)
def test_a_refused_run_base_is_the_named_cause(refused):
    halted = _halt(**refused)
    assert halted["halted"] == "test_verdict_empty"
    for named in ("run_base_mismatch", _SCRIPT_BASE, _MANIFEST_HEAD):
        assert named in halted["detail"]
    assert "the test leg returned no verdict" not in halted["detail"]


@pytest.mark.parametrize(
    "other",
    [{}, {"threw": "host leg broke"}, {"reverify": {"tests_run": 0, "reverify_error": "host leg broke"}}],
    ids=["no-cause", "verify-other", "reverify-other"],
)
def test_an_empty_verdict_with_any_other_cause_reads_as_before(other):
    halted = _halt(**other)
    assert halted["halted"] == "test_verdict_empty" and halted["detail"] == _NO_VERDICT


def test_the_composed_verify_leg_clears_an_earlier_refusal_before_each_run(monkeypatch):
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_test_leg_verdict import _script

    script = _script(monkeypatch)
    assert "const _runTests = async () => { _verifyTestThrew = null; try {" in script
    assert script.index("let _verifyTestThrew = null;") < script.index("const _runTests = async () =>")
