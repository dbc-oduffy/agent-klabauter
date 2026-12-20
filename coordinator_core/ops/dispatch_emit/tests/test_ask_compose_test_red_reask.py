"""The composed verify leg re-asks the worker once when the test leg reports a red this run broke, then re-runs and lands; a base red or a red that survives the re-ask never re-asks twice."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_NODE_ID = "tests/test_producer_runner.py::TestLedgerOperations::test_write_ok_row"
_MESSAGE = "AssertionError: output_path refused"
_REASK = {"nodes": [_NODE_ID], "detail": [{"node_id": _NODE_ID, "message": _MESSAGE}], "text": f"{_NODE_ID}: {_MESSAGE}"}
_RED = {"status": "fail", "tests_run": 3, "failing": [_NODE_ID]}
_GREEN = {"status": "pass", "tests_run": 3}

_HARNESS = """
let _halted = null; let _verify = null; const _logs = []; const _runId = 'run-1';
const log = (m) => _logs.push(m);
const _manifest = { review_declared_paths: ['pkg/runner.py'], test_targets: ['tests/test_producer_runner.py'] };
const _replies = %(replies)s;
const _agentCalls = []; const _testCalls = [];
const _haltOnUsageLimit = (e) => { throw e; };
const _errLimitText = () => null; const _USAGE_LIMIT_RE = /nomatch/;
const _agentHead = () => '';
const agent = async (prompt, opts) => { _agentCalls.push({ label: opts.label, prompt: String(prompt) }); return { status: 'DONE', paths: ['pkg/runner.py'] }; };
const engineOp = async (op, params) => { if (op === 'review.reverify.sample') return { sample: {}, written: {} }; _testCalls.push(op); return _replies.shift(); };
engineOp.directRun = true;
const _lateIds = []; let _verifyLateIds = []; const _testReuse = async () => null;
const _relayRetryOnce = async (_n, f) => f();
const _rpcRefusal = () => false; const _testRelayRecord = () => {}; const _lateFoldTake = () => {};
const %(resolver)s = async () => {};
const _lateFold = { ids: [], ran: false }; const _lateViaOp = true; const _lateFoldAct = async () => false;
const _fhDeferred = false; const _testWanted = true;
const _vAsk = async () => ({ items: [], conflicts: [], late_rows: [] });
let _vNudge = ''; let _vRe = false; let %(result_var)s = null; let %(evidence_var)s = null; let _trReasked = false;
let _firstHaltChanged = []; let _firstHaltLanded = [];
%(red_fix)s
%(run_tests)s
%(run_verify)s
(async () => {
  await _runVerify();
  console.log(JSON.stringify({ agentCalls: _agentCalls, testCalls: _testCalls, halted: _halted, logs: _logs }));
})().catch((e) => { console.log(JSON.stringify({ error: String((e && e.stack) || e) })); });
"""


@pytest.fixture(autouse=True)
def _literal_script_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The composed script must stay readable text: the harness slices `_redFix`, `_runTests` and `_runVerify` out of it."""
    from coordinator_core.ops.dispatch_emit import emit

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


def _script() -> str:
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        in_run_commit=True, **REVIEW_KW,
    )


def _slice(script: str, start: str, end: str) -> str:
    begin = script.index(start)
    return script[begin: script.index(end, begin) + len(end)]


def _drive(replies: list) -> dict:
    node = shutil.which("node")
    assert node is not None, "node is required: the leg is JS and a skip would pass the falsifier"
    script = _script()
    run_tests = _slice(script, "const _runTests = async", f"await {ask_compose._VERIFY_EVIDENCE_RESOLVE_FN}(); }};")
    run_verify = _slice(script, "const _runVerify = async", "return _verify; };")
    hoisted = "\n".join(re.findall(r"^[ \t]*const _[A-Z]{1,3}\d+ = .*$", script, re.M))
    program = hoisted + _HARNESS % {
        "replies": json.dumps(replies),
        "resolver": ask_compose._VERIFY_EVIDENCE_RESOLVE_FN,
        "result_var": ask_compose._VERIFY_TEST_RESULT_VAR,
        "evidence_var": ask_compose._VERIFY_TEST_EVIDENCE_VAR,
        "red_fix": _slice(script, "async function _redFix(", "\n  return _res;\n}"),
        "run_tests": run_tests,
        "run_verify": run_verify,
    }
    out = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, timeout=60, **no_console_creationflags()
    ).stdout
    got = json.loads(out.strip().splitlines()[-1])
    assert "error" not in got, got["error"]
    return got


def test_a_red_this_run_broke_is_re_asked_once_and_the_re_run_lands_with_no_halt() -> None:
    got = _drive([{**_RED, "reask": _REASK}, _GREEN])

    fixes = [c for c in got["agentCalls"] if c["label"] == HALT_FIX_LABEL]
    assert len(fixes) == 1, got
    assert _NODE_ID in fixes[0]["prompt"] and _MESSAGE in fixes[0]["prompt"]
    assert got["testCalls"] == ["verify.host_test_leg", "verify.host_test_leg"], got
    assert got["halted"] is None


def test_a_red_that_survives_the_re_ask_is_re_run_once_and_never_re_asked() -> None:
    got = _drive([{**_RED, "reask": _REASK}, {**_RED, "reask": _REASK}])

    assert len([c for c in got["agentCalls"] if c["label"] == HALT_FIX_LABEL]) == 1
    assert got["testCalls"] == ["verify.host_test_leg", "verify.host_test_leg"], got


def test_a_red_already_red_at_base_carries_no_reask_and_sends_no_worker() -> None:
    got = _drive([{**_RED}])

    assert [c for c in got["agentCalls"] if c["label"] == HALT_FIX_LABEL] == []
    assert got["testCalls"] == ["verify.host_test_leg"]


def test_the_commit_stage_and_the_verify_leg_share_one_red_fix_function() -> None:
    script = _script()

    assert script.count("async function _redFix(") == 1
    assert "Date.now" not in script.replace("`Date.now()`", "")
    assert script.count("await _redFix(") == 2
