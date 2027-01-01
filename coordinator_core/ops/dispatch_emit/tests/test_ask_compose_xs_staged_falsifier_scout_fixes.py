"""Focused unit tests for staged XS zero-doc fast path, pre-existing reverify reds, falsifier not_present backfill, and scout writes reminder."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_xs_fast_path import _REAL_OP_JS
from coordinator_core.ops.dispatch_emit import ask_compose, ask_contract
from coordinator_core.ops.dispatch_emit.ask_compose import (
    _FALSIFIER_SUFFIX_JS,
    _usage_limit_helper_js,
    compose_ask_script,
)
from coordinator_core.ops.dispatch_emit.emit import _JUDGE_VERDICT_RULES_JS
from coordinator_core.ops.dispatch_emit.tests._node_support import ledger_declarations
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_halt_commits_record import _compose
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _run_node(prog: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    out = subprocess.run(
        [node, "-e", prog],
        capture_output=True,
        text=True,
        timeout=30,
        **no_console_creationflags(),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _drive_post_verify(
    script: str,
    *,
    gate_obj: dict,
    manifest_obj: dict,
    review_reverify: dict | None = None,
    judge_reply: dict | None = None,
    test_result: dict | None = None,
    judged: bool = True,
) -> dict:
    if test_result is None:
        test_result = {
            "status": "pass",
            "tests_run": 2,
            "tests_failed": 0,
            "command": "pytest tests/test_unit.py",
            "summary": "2 passed in 0.1s",
        }
    if review_reverify is None:
        review_reverify = {"unapplied": [], "failing": []}
    if judge_reply is None:
        judge_reply = {"status": "met", "differs_from_baseline": True}
    judge_decl = ledger_declarations(script, judged=True)
    run_verify_start = script.index("    const _runVerify = async")
    ledger_end = script.index("\n", script.index("    _ledger = (_verify && Array.isArray(_verify.items))")) + 1
    verify_block = script[run_verify_start:ledger_end]
    prog = (
        "const _logs = []; const log = (m) => _logs.push(m);\n"
        "let _halted = null; const _runId = 'r1'; const _sizingRel = 'state/sizings/x.yaml'; const _planRel = 'docs/plans/x.md';\n"
        f"const _gate = {json.dumps(gate_obj)};\n"
        f"const _manifest = {json.dumps(manifest_obj)};\n"
        "const _lateViaOp = false;\n"
        "const _lateFold = { ids: null, ran: false };\n"
        "const _lateFoldTake = (_x) => { const _ids = _x?.late_rows; if (_x && typeof _x === 'object') delete _x.late_rows; if (Array.isArray(_ids)) _lateFold.ids = _ids; };\n"
        "const _vOwedIds = () => ['R1'];\n"
        "const _verifyItemsSchema = (s) => s;\n"
        "const _lateFoldAct = async () => false;\n"
        "const _runAcceptance = async () => {};\n"
        "const _verdictReports = [];\n"
        "const _testRelayRecord = () => {};\n"
        "const _testRelayHalt = () => {};\n"
        "let _testRelayFailure = null;\n"
        "const REPO_ROOT = 'REPO';\n"
        + _REAL_OP_JS.replace("const engineOp = ", "const _verdictOp = ")
        + "const engineOp = async (op, params) => op === 'dispatch.xs_verify_verdict' ? _verdictOp(op, params) : ({ exit_code: 0, detail: 'ok' });\n"
        + "engineOp.directRunUnrestricted = true;\n"
        "const _overlayVerify = async () => null;\n"
        + _usage_limit_helper_js()
        + "\nlet _fhDeferred = false; let _firstHaltChanged = null; let _firstHaltLanded = null;\n"
        "const _reviewReused = false; let _reverifyJoined = false; let _reviewReverify = null;\n"
        "const _events = [];\n"
        f"const _joinReverify = async () => {{ _events.push('joinReverify'); return {json.dumps(review_reverify)}; }};\n"
        "let _vAskCalls = 0;\n"
        f"const _vAskFn = async () => {{ _events.push('vAsk'); _vAskCalls++; return {{ all_of_pm_ask: true, conflicts: [], late_rows: [], items: [{{ id: 'R1', status: 'met' }}], judge: {json.dumps(judge_reply)} }}; }};\n"
        "let _testResult = null; let _falsifierResult = null; let _ledger = null; let _docs = null;\n"
        + judge_decl
        + "const _testInfraFix = async () => {};\n"
        "const _resolveVerifyEvidence = async () => {};\n"
        "let _verifyLateIds = []; const _lateLeg = null; const _verifications = []; const _GATED = [];\n"
        "const _testOwed = () => true; const _testWanted = true;\n"
        "const _testRan = () => !!(_verifyTest && typeof _verifyTest.status === 'string');\n"
        "const _docsWanted = false;\n"
        "let _verify = null; let _verifyTest = null; let _verifyEvidence = null;\n"
        "let _vNudge = ''; let _vMissing = ''; let _vRe = false;\n"
        "const _vAsk = () => _vAskFn();\n"
        f"const _runTests = async () => {{ _events.push('runTests'); _verifyTest = {json.dumps(test_result)}; _lateFoldTake(_verifyTest); }};\n"
        + verify_block
        + "\nconsole.log(JSON.stringify({ vAskCalls: _vAskCalls, events: _events, verify: _verify, falsifierResult: _falsifierResult, halted: _halted }));\n"
        "  })();\n"
    )
    # _runVerify block opens inside `else {` in compose_ask_script; wrap only the extracted statements in an async IIFE.
    # Strip any trailing `}` belonging to the enclosing `else {` if present.
    lines = prog.splitlines()
    if lines[-2].strip() == "}":
        lines.pop(-2)
    # Replace the first line of verify_block context with an async IIFE opener right before `const _runVerify = async`.
    text = "\n".join(lines).replace("    const _runVerify = async", "(async () => {\n    const _runVerify = async", 1)
    return _run_node(text)


@pytest.mark.spawns_process
def test_staged_xs_twin_uses_gate_arm_for_zero_doc_fast_path(monkeypatch):
    monkeypatch.setattr(ask_compose, "_criterion_judge_brief", lambda *a, **kw: ("judge prompt", {"type": "object"}))
    script = _compose(monkeypatch, in_run_commit=True)
    out = _drive_post_verify(
        script,
        gate_obj={"arm": "xs", "tshirt": None},
        manifest_obj={"tshirt": None, "ledger_item_ids": ["R1"]},
    )
    assert out["halted"] is None
    assert out["vAskCalls"] == 0
    assert out["events"] == ["joinReverify", "runTests"]
    assert out["falsifierResult"]["status"] == "met"


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "reverify,expect_status",
    [
        ({"unapplied": [], "failing": ["a::t_pre"], "pre_existing": ["a::t_pre"]}, "met"),
        ({"unapplied": [], "failing": ["a::t_pre", "b::t_new"], "pre_existing": ["a::t_pre"]}, "not_met"),
    ],
    ids=["reverify0-0", "reverify1-1"],
)
def test_xs_zero_doc_reverify_ignores_pre_existing_reds_only(monkeypatch, reverify, expect_status):
    monkeypatch.setattr(ask_compose, "_criterion_judge_brief", lambda *a, **kw: ("judge prompt", {"type": "object"}))
    script = _compose(monkeypatch, in_run_commit=True)
    out = _drive_post_verify(
        script,
        gate_obj={"arm": "xs", "tshirt": None},
        manifest_obj={"tshirt": None, "ledger_item_ids": ["R1"]},
        review_reverify=reverify,
    )
    assert out["halted"] is None
    assert out["vAskCalls"] == 0
    assert [item["status"] for item in out["verify"]["items"]] == [expect_status]


@pytest.mark.spawns_process
def test_falsifier_suffix_js_guides_not_present_when_spec_is_null():
    null_res = _run_node(f"const _falsifierSpec = null; console.log(JSON.stringify({{ s: {_FALSIFIER_SUFFIX_JS} }}));")
    text = null_res["s"]
    assert "verdict:'not_present'" in text
    assert "present:false,ran:false" in text
    assert "output_anchor:" in text
    assert "output_anchor:<observed>" in text

    spec_res = _run_node(
        f"const _falsifierSpec = {{ how: 'pytest', baseline_output: 'fail', expected_when_true: 'pass', authored_by: 'scout' }}; "
        f"console.log(JSON.stringify({{ s: {_FALSIFIER_SUFFIX_JS} }}));"
    )
    assert "recorded falsifier (authored before any change by scout" in spec_res["s"]


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "observed,test_summary,expected_anchor",
    [
        ([{"kind": "command", "ref": "pytest", "result": "4 passed"}], "fallback summary", "4 passed"),
        ([{"kind": "command", "ref": "pytest", "output": "ok output"}], "fallback summary", "ok output"),
        (["5 passed via string"], "fallback summary", "5 passed via string"),
        ("single observed string", "fallback summary", "single observed string"),
        ([{"kind": "command", "ref": "", "result": ""}], "2 passed in 0.1s", "2 passed in 0.1s"),
    ],
)
def test_judge_not_present_blank_anchor_backfilled_before_judge_rules(monkeypatch, observed, test_summary, expected_anchor):
    monkeypatch.setattr(ask_compose, "_criterion_judge_brief", lambda *a, **kw: ("judge prompt", {"type": "object"}))
    script = _compose(monkeypatch, in_run_commit=True)
    judge_reply = {
        "status": "met",
        "differs_from_baseline": True,
        "observed": observed,
        "falsifier": {"present": False, "ran": False, "verdict": "not_present", "output_anchor": ""},
    }
    out = _drive_post_verify(
        script,
        gate_obj={"arm": "s", "tshirt": "S"},
        manifest_obj={"tshirt": "S", "ledger_item_ids": ["R1"]},
        judge_reply=judge_reply,
        test_result={
            "status": "pass",
            "tests_run": 2,
            "tests_failed": 0,
            "command": "pytest tests/test_unit.py",
            "summary": test_summary,
        },
    )
    assert out["vAskCalls"] == 1
    if isinstance(observed, list):
        assert out["falsifierResult"]["status"] == "met"
        assert out["falsifierResult"]["falsifier"]["output"] == expected_anchor
    assert out["falsifierResult"]["falsifier"]["output_anchor"] == expected_anchor
    assert out["verify"]["judge"] == judge_reply


def test_scout_paragraph_one_reminds_writes_and_xs_intent_for_deliverables_without_changing_contract():
    assert "DELIVERY.md" not in ask_contract.SCOUT_RETURN_CLAUSE
    script = compose_ask_script(
        repo_root=".",
        prompt="Create DELIVERY.md summarizing foo.py",
        sizing_rel=None,
        run_id="check",
        session_id=None,
    )
    assert "deliverable/summary file requested" in script
    assert "DELIVERY.md); on XS, name it in " in script
    assert "for X1." in script
    assert script.index("deliverable/summary file requested") < script.index("Your closing acts, in order")
