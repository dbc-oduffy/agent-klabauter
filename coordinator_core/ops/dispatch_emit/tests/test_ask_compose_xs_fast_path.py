"""Tests for XS effort emission and zero-doc verify fast path in ask_compose."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import (
    _LOW_EFFORT_LABELS,
    _placed_leg_js,
    _usage_limit_helper_js,
    compose_ask_script,
)
from coordinator_core.ops.dispatch_emit.ask_contract import delivery_note_rel
from coordinator_core.ops.dispatch_emit.emit import _JUDGE_VERDICT_RULES_JS
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_halt_commits_record import _compose
from coordinator_core.win_portability import no_console_creationflags

_REPO = Path(ask_compose.__file__).resolve().parents[3]
_OP_CALL = (
    "from coordinator_core.ops.dispatch_emit.xs_verify_verdict import _handler; import json, sys; "
    "print(json.dumps(_handler(json.load(sys.stdin))))"
)
#: A node `engineOp` that answers `dispatch.xs_verify_verdict` by running the real handler in a Python child.
_REAL_OP_JS = (
    "const _cp = process.getBuiltinModule('child_process');\n"
    "const engineOp = async (op, params) => { if (op !== 'dispatch.xs_verify_verdict') throw new Error('unexpected op ' + op); "
    f"return JSON.parse(_cp.execFileSync({json.dumps(sys.executable)}, ['-c', {json.dumps(_OP_CALL)}], "
    f"{{ input: JSON.stringify(params), cwd: {json.dumps(str(_REPO))}, windowsHide: true, "
    f"env: {{ ...process.env, PYTHONPATH: {json.dumps(str(_REPO))} }} }}).toString()); }};\n"
)


def _run_node(prog: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    out = subprocess.run(
        [node, "-"],
        input=prog,
        capture_output=True,
        text=True,
        timeout=30,
        **no_console_creationflags(),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_sizing_labels_in_low_effort_labels_and_emitted_low():
    for lbl in ("size", "size-retry", "size-reword"):
        assert lbl in _LOW_EFFORT_LABELS
    script = compose_ask_script(
        repo_root=".",
        prompt="Fix typo in foo.py",
        sizing_rel=None,
        run_id="check",
        session_id=None,
    )
    for lbl in ("size", "size-retry", "size-reword"):
        m = re.search(r"label:\s*'" + re.escape(lbl) + r"'[^}]*?effort:\s*'([^']+)'", script)
        assert m is not None, f"missing agent call for {lbl}"
        assert m.group(1) == "low", f"expected low effort for {lbl}, got {m.group(1)}"


def _extract_group_and_launch_row(script: str) -> str:
    start = script.index("  async function _groupRun(r) {")
    end = script.index("  const _checkpointWaves =", start)
    return script[start:end]


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "gate_tshirt,manifest_tshirt,expected",
    [
        ("XS", None, "low"),
        ("xs", None, "low"),
        (None, "XS", "low"),
        (None, "xs", "low"),
        ("S", "XS", "medium"),
        (None, "M", "medium"),
        ("S", None, "medium"),
    ],
)
def test_group_run_and_launch_row_effort_by_tshirt(monkeypatch, gate_tshirt, manifest_tshirt, expected):
    script = _compose(monkeypatch, in_run_commit=True)
    region = _extract_group_and_launch_row(script)
    prog = (
        "const _calls = [];\n"
        "const agent = (prompt, opts) => { _calls.push(opts); return Promise.resolve('DONE: ok'); };\n"
        f"const _gate = {json.dumps({'tshirt': gate_tshirt} if gate_tshirt is not None else {})};\n"
        f"const _manifest = {{ tshirt: {json.dumps(manifest_tshirt)}, rows: [{{ id: 'R1', group: 'G1', writes: ['a.py'] }}] }};\n"
        "const _groups = {}; const _rows = {}; const _contOf = {}; let _execLaunched = 0;\n"
        "const _rowPrompt = (r) => 'prompt ' + r.id;\n"
        "function _groupPrompt(g) { return 'group ' + g; }\n"
        "const _memberResult = (res, id) => res;\n"
        "const _runRow = (_id, _deps, _b, fn) => fn();\n"
        "let _halted = null; const _runId = 'r1';\n"
        "const _placeLeg = async (_leg, _extra, local) => local('');\n"
        + ask_compose._EXEC_NULL_REPLY_JS
        + region
        + "\n(async () => {\n"
        "  _launchRow({ id: 'R1', agent_type: 'coordinator:executor', model: 'sonnet', writes: ['a.py'] });\n"
        "  await _rows['R1'];\n"
        "  _launchRow({ id: 'R2', group: 'G1', agent_type: 'coordinator:executor', model: 'sonnet', writes: ['b.py'] });\n"
        "  await _rows['R2'];\n"
        "  console.log(JSON.stringify({ efforts: _calls.map((c) => c.effort) }));\n"
        "})();\n"
    )
    out = _run_node(prog)
    assert out["efforts"] == [expected, expected]


def _drive_verify(
    script: str,
    *,
    tshirt: str = "XS",
    docs_wanted: bool = False,
    doc_writes: list[str] | None = None,
    verdict_reports: list | None = None,
    v_missing: str = "",
    test_wanted: bool = True,
    test_result: dict | None = None,
    review_reverify: dict | None = None,
    review_reused: bool = False,
    fh_deferred: bool = False,
    owed_ids: list[str] | None = None,
    judged: bool = True,
    engine_js: str | None = None,
) -> dict:
    if test_result is None:
        test_result = {
            "status": "pass",
            "tests_run": 3,
            "tests_failed": 0,
            "command": "pytest tests/test_foo.py",
            "summary": "3 passed in 0.2s",
        }
    if review_reverify is None:
        review_reverify = {"unapplied": [], "failing": []}
    if owed_ids is None:
        owed_ids = ["R1"]
    manifest_obj: dict = {"tshirt": tshirt, "ledger_item_ids": owed_ids}
    if doc_writes is not None:
        manifest_obj["doc_writes"] = doc_writes

    # Extract _runVerify through the reverify-rerun line and drive it under Node.
    prog = (
        "const _logs = []; const log = (m) => _logs.push(m);\n"
        + (_REAL_OP_JS if engine_js is None else engine_js)
        + "let _halted = null; const _runId = 'r1'; const _sizingRel = 'state/sizings/x.yaml'; const _planRel = 'docs/plans/x.md';\n"
        f"const _gate = {{ tshirt: {json.dumps(tshirt)} }};\n"
        f"const _manifest = {json.dumps(manifest_obj)};\n"
        "const _lateViaOp = false;\n"
        "const _lateFold = { ids: null, ran: false };\n"
        "const _lateFoldTake = (_x) => {\n"
        "  const _ids = _x?.late_rows;\n"
        "  if (_x && typeof _x === 'object') delete _x.late_rows;\n"
        "  if (Array.isArray(_ids) && _ids.every((id) => typeof id === 'string' && id.trim())) _lateFold.ids = _ids;\n"
        "};\n"
        f"const _vOwedIds = () => {json.dumps(owed_ids)};\n"
        "const _verifyItemsSchema = (s) => s;\n"
        "const _lateFoldAct = async () => false;\n"
        "const _runAcceptance = async () => {};\n"
        f"const _verdictReports = {json.dumps(verdict_reports or [])};\n"
        "const _testRelayRecord = () => {};\n"
        "let _testRelayFailure = null;\n"
        "const _overlayVerify = async () => null;\n"
        + _usage_limit_helper_js()
        + f"\nlet _fhDeferred = {json.dumps(fh_deferred)};\n"
        "let _firstHaltChanged = null; let _firstHaltLanded = null;\n"
        f"const _reviewReused = {json.dumps(review_reused)};\n"
        "let _reverifyJoined = false;\n"
        "let _reviewReverify = null;\n"
        "const _events = [];\n"
        f"const _joinReverify = async () => {{ _events.push('joinReverify'); return {json.dumps(review_reverify)}; }};\n"
        "let _vAskCalls = 0;\n"
        "const _vAskFn = async () => { _events.push('vAsk'); _vAskCalls++; return { all_of_pm_ask: true, conflicts: [], late_rows: [], items: _vOwedIds().map((id) => ({ id, status: 'met' })), judge: { status: 'met', differs_from_baseline: true } }; };\n"
        "let _testResult = null; let _falsifierResult = null; let _ledger = null; let _docs = null;\n"
        f"const _judgeRules = {_JUDGE_VERDICT_RULES_JS};\n"
        "const _testInfraFix = async () => {};\n"
        "const _resolveVerifyEvidence = async () => {};\n"
        "let _verifyLateIds = [];\n"
        "const _lateLeg = null;\n"
        "const _verifications = [];\n"
        "const _GATED_LIST = [];\n"
    )
    run_verify_start = script.index("    const _runVerify = async")
    prog += (
        f"const _testOwed = () => {json.dumps(test_wanted)};\n"
        f"const _testWanted = {json.dumps(test_wanted)};\n"
        "const _testRan = () => !!(_verifyTest && typeof _verifyTest.status === 'string');\n"
        f"const _docsWanted = {json.dumps(docs_wanted)};\n"
        "let _verify = null; let _verifyTest = null; let _verifyEvidence = null;\n"
        f"let _vNudge = ''; let _vMissing = {json.dumps(v_missing)}; let _vRe = false;\n"
        "const _vAsk = () => _vAskFn();\n"
        f"const _runTests = async () => {{ _events.push('runTests'); _verifyTest = {json.dumps(test_result)}; _lateFoldTake(_verifyTest); }};\n"
    )
    # Extract just `_runVerify` through the `if (!_halted && ... _reviewReverify.unapplied...)` line, plus `_testResult`, `_falsifierResult`, `_ledger`
    reverify_rerun_end = script.index("\n", script.index("_reviewReverify.failing.length))) { _verify = await _runVerify(); }")) + 1
    core_verify = script[run_verify_start:reverify_rerun_end]
    # The relay prompt names the composed script's shared body blocks: carry each one in.
    prog += "".join(f"{ln}\n" for ln in re.findall(r"^const _BB\d+ = [^\n]*$", script, re.M))
    prog += core_verify + "\n"
    prog += (
        "async function _main() {\n"
        "  if (_testWanted && _verify && _verify.test) { _testResult = _verify.test; }\n"
    )
    if judged:
        prog += "  _falsifierResult = (_verify && _verify.judge) ? _judgeRules(_verify.judge, []) : null;\n"
    prog += (
        "  _ledger = (_verify && Array.isArray(_verify.items)) ? { all_of_pm_ask: _verify.all_of_pm_ask === true, items: _verify.items, conflicts: Array.isArray(_verify.conflicts) ? _verify.conflicts : [] } : null;\n"
        "  console.log(JSON.stringify({\n"
        "    vAskCalls: _vAskCalls,\n"
        "    events: _events,\n"
        "    verify: _verify,\n"
        "    ledger: _ledger,\n"
        "    testResult: _testResult,\n"
        "    falsifierResult: _falsifierResult,\n"
        "    lateFoldIds: _lateFold.ids,\n"
        "    halted: _halted,\n"
        "    relayCalls: typeof _relayCalls === 'undefined' ? [] : _relayCalls.map((c) => ({ opts: c.opts, prompt: c.prompt })),\n"
        "  }));\n"
        "}\n"
        "_main();\n"
    )
    return _run_node(prog)


@pytest.mark.spawns_process
@pytest.mark.parametrize("judged", [True, False])
def test_xs_zero_doc_verify_fast_path_skips_vask(monkeypatch, judged):
    if judged:
        monkeypatch.setattr(ask_compose, "_criterion_judge_brief", lambda *a, **kw: ("judge prompt", {"type": "object"}))
    else:
        monkeypatch.setattr(ask_compose, "_criterion_judge_brief", lambda *a, **kw: None)
    script = _compose(monkeypatch, in_run_commit=True)
    out = _drive_verify(script, judged=judged)
    assert out["halted"] is None
    assert out["vAskCalls"] == 0
    assert out["events"] == ["joinReverify", "runTests"]
    assert out["lateFoldIds"] == []
    assert out["testResult"]["status"] == "pass"
    assert out["ledger"] == {
        "all_of_pm_ask": True,
        "conflicts": [],
        "items": [
            {
                "id": "R1",
                "status": "met",
                "wired": True,
                "command": "pytest tests/test_foo.py",
                "observed": "3 passed in 0.2s",
                "evidence": "3 passed in 0.2s",
            }
        ],
    }
    if judged:
        assert out["falsifierResult"]["status"] == "met"
        assert out["falsifierResult"]["differs_from_baseline"] is True
        assert out["falsifierResult"]["observation"] == "3 passed in 0.2s"
        assert out["falsifierResult"]["reason"] == "XS host test leg and review passed"
        assert out["falsifierResult"]["sidecar_path"] is None
        assert out["falsifierResult"]["observed"] == [
            {"kind": "command", "ref": "pytest tests/test_foo.py", "result": "3 passed in 0.2s"}
        ]
        assert out["falsifierResult"]["falsifier"] == {
            "present": True,
            "ran": True,
            "verdict": "pass",
            "output": "3 passed in 0.2s",
            "output_anchor": "3 passed in 0.2s",
        }
    else:
        assert "judge" not in out["verify"]


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "overrides",
    [
        {"tshirt": "S"},
        {"docs_wanted": True, "doc_writes": [delivery_note_rel("run-1"), "docs/wiki/x.md"]},
        {"docs_wanted": True, "verdict_reports": [{"row": "R1"}]},
        {"fh_deferred": True},
    ],
)
def test_verify_agent_still_runs_off_the_xs_zero_doc_route(monkeypatch, overrides):
    script = _compose(monkeypatch, in_run_commit=True)
    out = _drive_verify(script, **overrides)
    assert out["vAskCalls"] == 1
    assert "vAsk" in out["events"]


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "overrides,why",
    [
        ({"v_missing": "missing artifact"}, "verify artifact missing: missing artifact"),
        ({"test_wanted": False}, "names no scoped test target"),
        ({"test_result": {"status": "fail", "tests_run": 3, "tests_failed": 1}}, "scoped tests fail"),
        ({"test_result": {"status": "pass", "tests_run": 0, "tests_failed": 0}}, "ran zero tests"),
        ({"test_result": {"status": "pass", "tests_run": 3, "tests_failed": 1}}, "scoped tests failed: 1"),
        ({"review_reverify": {"unapplied": ["x"], "failing": []}}, "unapplied or failing"),
        ({"review_reverify": {"unapplied": [], "failing": ["t"]}}, "unapplied or failing"),
    ],
)
def test_xs_unmet_verify_is_a_deterministic_not_met_with_no_verify_agent(monkeypatch, overrides, why):
    script = _compose(monkeypatch, in_run_commit=True)
    out = _drive_verify(script, **overrides)
    assert out["vAskCalls"] == 0
    assert "vAsk" not in out["events"]
    assert out["halted"] is None
    assert out["lateFoldIds"] == []
    assert [i["status"] for i in out["verify"]["items"]] == ["not_met"]
    assert why in out["verify"]["items"][0]["evidence"]


@pytest.mark.spawns_process
def test_xs_zero_doc_verify_fast_path_allows_delivery_note_with_docs_wanted(monkeypatch):
    script = _compose(monkeypatch, in_run_commit=True, run_id="check")
    out = _drive_verify(script, docs_wanted=True, doc_writes=[delivery_note_rel("check")])
    assert out["halted"] is None
    assert out["vAskCalls"] == 0
    assert "vAsk" not in out["events"]


@pytest.mark.spawns_process
@pytest.mark.parametrize("mode", ["direct_run", "not_direct_run", "no_engine_op"])
def test_place_leg_bypasses_remote_probe_on_direct_run(mode):
    place_js = _placed_leg_js("ask-x-1", "/fixture/repo", "/fixture/repo/state/run/ask-x-1")
    if mode == "direct_run":
        engine_setup = "const engineOp = async () => ({}); engineOp.directRun = true;\n"
    elif mode == "not_direct_run":
        engine_setup = "const engineOp = async () => ({}); engineOp.directRun = false;\n"
    else:
        engine_setup = "const engineOp = undefined;\n"
    prog = (
        engine_setup
        + "const r = { id: 'C1', brief_path: 'scratch/b.md', model: 'sonnet', writes: ['a.py'] };\n"
        + place_js
        + "\n(async () => {\n"
        "  let seen = null;\n"
        "  const res = await _placeLeg('executor', '', (p) => { seen = p; return 'LOCAL'; });\n"
        "  console.log(JSON.stringify({ res, seen }));\n"
        "})();\n"
    )
    out = _run_node(prog)
    assert out["res"] == "LOCAL"
    if mode == "direct_run":
        assert out["seen"] == ""
    else:
        assert "agent_leg_remote --argv " in out["seen"]


def test_size_work_and_code_reviewer_remain_agent_calls(monkeypatch):
    sizing_script = compose_ask_script(
        repo_root=".",
        prompt="Fix typo in foo.py",
        sizing_rel=None,
        run_id="check",
        session_id=None,
    )
    for lbl in ("size", "size-retry", "size-reword"):
        m = re.search(r"label:\s*'" + re.escape(lbl) + r"'", sizing_script)
        assert m is not None, lbl
        line_start = sizing_script.rfind("\n", 0, m.start()) + 1
        ctx = sizing_script[line_start : m.start()]
        assert "agent(" in ctx and "engineOp(" not in ctx[ctx.rfind("agent(") :], lbl
    script = _compose(monkeypatch, in_run_commit=True)
    group_and_launch = _extract_group_and_launch_row(script)
    assert "await agent(" in group_and_launch
    assert "engineOp(" not in group_and_launch
    m_rev = re.search(r"label:\s*'review:coordinator:code-reviewer'", script)
    assert m_rev is not None
    rev_start = script.rfind("\n", 0, m_rev.start()) + 1
    ctx_rev = script[rev_start : m_rev.start()]
    assert "agent(" in ctx_rev and "engineOp(" not in ctx_rev[ctx_rev.rfind("agent(") :]


def _node_gate_harness(mode: str) -> str:
    if mode == "unrestricted":
        engine_setup = (
            "const engineOp = async (op, params) => { _engineCalls.push({ op, params }); "
            "return { ok: true, op, params }; };\n"
            "engineOp.directRunUnrestricted = true;\n"
        )
    elif mode == "restricted":
        engine_setup = (
            "const engineOp = async (op, params) => { _engineCalls.push({ op, params }); "
            "return { ok: true, op, params }; };\n"
            "engineOp.directRunUnrestricted = false;\n"
        )
    else:
        engine_setup = "const engineOp = undefined;\n"
    return (
        "const _agentCalls = []; const _engineCalls = [];\n"
        "const agent = async (prompt, opts) => { _agentCalls.push({ prompt, opts }); "
        "return { stage_reply: { via: 'agent', label: opts.label }, exit_code: 0, detail: 'ok', committed: true }; };\n"
        + engine_setup
    )


@pytest.mark.spawns_process
@pytest.mark.parametrize("mode", ["unrestricted", "restricted", "no_engine_op"])
def test_stage_recover_gates_non_wait_on_direct_run_unrestricted(mode):
    js = ask_compose._stage_recover_js(head="H", anchor="A", repo_root="/r", run_id="r1")
    prog = (
        _node_gate_harness(mode)
        + "const _runId = 'r1'; const _sizingRel = 'state/sizings/x.yaml'; const _planRel = 'docs/plans/x.md';\n"
        "const _crossRepoApproved = false; const _SESSION_ID = 's1'; const _writes = ['a.py']; const _gated = false;\n"
        "const _gate = {}; let _stageReadSeq = 0; let _stageRecover; let _stageHold;\n"
        + js
        + "\n(async () => {\n"
        "  const nonWait = await _stageRecover(null);\n"
        "  const waitHold = await _stageHold({ blockers: ['b1'], deadline: 9999999999 });\n"
        "  console.log(JSON.stringify({ agentCalls: _agentCalls, engineCalls: _engineCalls, nonWait, waitHold }));\n"
        "})();\n"
    )
    out = _run_node(prog)
    if mode == "unrestricted":
        assert [c["op"] for c in out["engineCalls"]] == ["dispatch.ask_stage"]
        assert out["nonWait"]["stage_reply"]["ok"] is True
        assert len(out["agentCalls"]) == 1
        assert out["agentCalls"][0]["opts"]["label"] == "blitz-stage-read"
        assert "blitz-stage-read-hold-" in out["agentCalls"][0]["prompt"]
    else:
        assert out["engineCalls"] == []
        assert len(out["agentCalls"]) == 2
        assert "blitz-stage-read-recover-" in out["agentCalls"][0]["prompt"]
        assert "blitz-stage-read-hold-" in out["agentCalls"][1]["prompt"]


@pytest.mark.spawns_process
@pytest.mark.parametrize("mode", ["unrestricted", "restricted", "no_engine_op"])
def test_blitz_stage_read_gates_on_direct_run_unrestricted(monkeypatch, mode):
    script = _compose(
        monkeypatch,
        in_run_commit=True,
        wrap_stage=lambda text, agent_prefix_var=None: ("  async function planBlitz(args) { return {}; }", ["Size"]),
    )
    m = re.search(r"  const _blitzStageRead = async \(\) => \{.*?\n  \};", script, re.S)
    assert m is not None
    prog = (
        _node_gate_harness(mode)
        + "const _runId = 'r1'; const _planRel = 'docs/plans/p.md'; const _sizingRel = 'state/sizings/s.yaml';\n"
        "const _crossRepoApproved = true; const _SESSION_ID = 's1'; const _gate = { resume_rows: ['C1'] };\n"
        "let _diskHalt = null; let _stageRecovered = false; const _adopted = [];\n"
        "const _agentHead = () => 'HEAD'; const _BB0 = '';\n"
        + "".join(f"const {n} = '';\n" for n in sorted(set(re.findall(r"_BB\d+", m.group(0))) - {"_BB0"}))
        + "".join(f"const {n} = {{}};\n" for n in sorted(set(re.findall(r"_SJ\d+", m.group(0)))))
        + "const _adoptStageReply = async (sr) => { _adopted.push(sr); };\n"
        + m.group(0)
        + "\n(async () => {\n"
        "  await _blitzStageRead();\n"
        "  console.log(JSON.stringify({ agentCalls: _agentCalls, engineCalls: _engineCalls, stageRecovered: _stageRecovered, adopted: _adopted, diskHalt: _diskHalt }));\n"
        "})();\n"
    )
    out = _run_node(prog)
    assert out["diskHalt"] is None
    assert out["stageRecovered"] is True
    assert len(out["adopted"]) == 1
    if mode == "unrestricted":
        assert [c["op"] for c in out["engineCalls"]] == ["dispatch.ask_stage"]
        assert out["engineCalls"][0]["params"] == {
            "run_id": "r1",
            "plan_path": "docs/plans/p.md",
            "cross_repo_approved": True,
            "session_id": "s1",
            "only_rows": ["C1"],
            "commit_sizing_path": "state/sizings/s.yaml",
        }
        assert out["agentCalls"] == []
    else:
        assert out["engineCalls"] == []
        assert len(out["agentCalls"]) == 1
        assert out["agentCalls"][0]["opts"]["label"] == "blitz-stage-read"


@pytest.mark.spawns_process
@pytest.mark.parametrize("mode", ["unrestricted", "restricted", "no_engine_op"])
def test_overlay_verify_call_gates_on_direct_run_unrestricted(tmp_path, mode):
    call = ask_compose._overlay_verify_call(head="H", anchor="A", repo_root=tmp_path.as_posix(), run_id="r1")
    prog = (
        _node_gate_harness(mode)
        + f"const _runId = 'r1'; const REPO_ROOT = {json.dumps(tmp_path.as_posix())};\n"
        "(async () => {\n"
        f"  const res = await {call};\n"
        "  console.log(JSON.stringify({ agentCalls: _agentCalls, engineCalls: _engineCalls, res }));\n"
        "})();\n"
    )
    out = _run_node(prog)
    if mode == "unrestricted":
        assert out["engineCalls"] == [{"op": "verify.host_overlay", "params": {"run_id": "r1", "repo_root": tmp_path.as_posix()}}]
        assert out["agentCalls"] == []
    else:
        assert out["engineCalls"] == []
        assert len(out["agentCalls"]) == 1
        assert out["agentCalls"][0]["opts"]["label"] == "overlay-verify"


@pytest.mark.spawns_process
@pytest.mark.parametrize("mode", ["unrestricted", "restricted", "no_engine_op"])
@pytest.mark.parametrize("roadmap_scope", [False, True])
def test_commit_stage_call_gates_on_direct_run_unrestricted(monkeypatch, tmp_path, mode, roadmap_scope):
    monkeypatch.setattr(ask_compose, "params_writer_bound", lambda *a, **kw: True)
    call = ask_compose._commit_stage_call(
        head="H", anchor="A", repo_root=tmp_path.as_posix(), run_id="r1", script_path="s.mjs",
    )
    scope_vars = (
        ""
        if roadmap_scope and mode == "unrestricted"
        else "let _testResult = { status: 'pass', tests_run: 2, tests_failed: 0, baseline: null };\n"
        "let _consumedReturns = { C1: { ok: true } };\n"
        "let _retestAttempts = 1; let _retestWitness = 'w1'; let _docs = { doc_paths: ['docs/a.md'] };\n"
    )
    prog = (
        _node_gate_harness(mode)
        + "const _runId = 'r1'; const _RUN_TOKEN = '0123456789abcdef0123456789abcdef';\n"
        "const _nextAction = { params: { extra: 'v' } };\n"
        "const _terminalCommitParamsLine = (p) => JSON.stringify(p);\n"
        + scope_vars
        + "(async () => {\n"
        f"  const res = await {call};\n"
        "  console.log(JSON.stringify({ agentCalls: _agentCalls, engineCalls: _engineCalls, res }));\n"
        "})();\n"
    )
    out = _run_node(prog)
    if mode == "unrestricted":
        assert len(out["engineCalls"]) == 1
        assert out["engineCalls"][0]["op"] == "dispatch.host_land_run"
        p = out["engineCalls"][0]["params"]
        assert p["extra"] == "v"
        assert p["run_id"] == "r1"
        assert p["run_token"] == "0123456789abcdef0123456789abcdef"
        assert p["script_path"] == "s.mjs"
        assert out["agentCalls"] == []
    else:
        assert out["engineCalls"] == []
        assert len(out["agentCalls"]) == 1
        assert out["agentCalls"][0]["opts"]["label"] == "commit"


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "engine_js,why",
    [
        (
            "const engineOp = undefined;\n"
            "const agent = async () => { throw new Error('relay down'); };\n",
            "relay down",
        ),
        (
            "const engineOp = undefined;\n"
            "const agent = async () => ({ error: 'denied by guard' });\n",
            "denied by guard",
        ),
        ("const engineOp = undefined;\nconst agent = async () => null;\n", "no verdict"),
        ("const engineOp = async () => { throw new Error('op down'); };\n", "op down"),
        ("const engineOp = async () => ({ error: 'bad params' });\n", "bad params"),
    ],
)
def test_xs_verdict_op_failure_halts_as_a_named_engine_fault_never_a_not_met(monkeypatch, engine_js, why):
    monkeypatch.setattr(ask_compose, "_criterion_judge_brief", lambda *a, **kw: ("judge prompt", {"type": "object"}))
    script = _compose(monkeypatch, in_run_commit=True)
    out = _drive_verify(script, engine_js=engine_js)
    assert out["vAskCalls"] == 0
    assert "vAsk" not in out["events"]
    assert out["verify"] is None and out["ledger"] is None
    halted = out["halted"]
    assert halted["halted"] == "ledger-check" and halted["kind"] == "ledger-check"
    assert halted["xs_verdict_op_failed"] is True
    assert ask_compose.XS_VERDICT_OP_FAILED in halted["reason"]
    assert why in halted["detail"]
    assert halted["items"] == []
    assert halted["run_id"] == "r1" and halted["sizing"] == "state/sizings/x.yaml"
    assert any(a.endswith(f"/{ask_compose.ASK_VERIFY_LABEL}/") for a in halted["artifacts"])
    assert "refire the verdict" in halted["next_action"] and "state/sizings/x.yaml" in halted["next_action"]


_RELAY_AGENT_JS = (
    "const engineOp = undefined;\n"
    "const _cp = process.getBuiltinModule('child_process');\n"
    "const _relayCalls = [];\n"
    "const agent = async (prompt, opts) => {\n"
    "  _relayCalls.push({ prompt: String(prompt), opts });\n"
    "  const m = /dispatch\\.xs_verify_verdict '(\\{.*?\\})'/s.exec(String(prompt));\n"
    "  if (!m) throw new Error('relay prompt carries no params: ' + String(prompt).slice(0, 200));\n"
    f"  return JSON.parse(_cp.execFileSync({json.dumps(sys.executable)}, ['-c', {json.dumps(_OP_CALL)}], "
    f"{{ input: m[1], cwd: {json.dumps(str(_REPO))}, windowsHide: true, "
    f"env: {{ ...process.env, PYTHONPATH: {json.dumps(str(_REPO))} }} }}).toString());\n"
    "};\n"
)


@pytest.mark.spawns_process
@pytest.mark.parametrize("judged", [True, False])
def test_xs_zero_doc_verify_with_no_engine_op_relays_the_verdict_through_one_op_relay_leg(monkeypatch, judged):
    monkeypatch.setattr(
        ask_compose, "_criterion_judge_brief", lambda *a, **kw: ("judge prompt", {"type": "object"}) if judged else None
    )
    script = _compose(monkeypatch, in_run_commit=True)
    out = _drive_verify(script, judged=judged, engine_js=_RELAY_AGENT_JS)
    assert out["halted"] is None
    assert out["vAskCalls"] == 0
    assert "vAsk" not in out["events"]
    assert [i["status"] for i in out["verify"]["items"]] == ["met"]
    assert "xs verdict op failed" not in out["verify"]["items"][0]["evidence"]
    assert ("judge" in out["verify"]) is judged
    assert len(out["relayCalls"]) == 1
    call = out["relayCalls"][0]
    assert call["opts"]["agentType"] == "coordinator:op-relay"
    assert "dispatch.xs_verify_verdict" in call["prompt"]
    assert '"owed_ids":["R1"]' in call["prompt"]
    assert f'"judged":{str(judged).lower()}' in call["prompt"]


@pytest.mark.spawns_process
def test_xs_relay_reply_with_stringified_fields_still_meets(monkeypatch):
    monkeypatch.setattr(ask_compose, "_criterion_judge_brief", lambda *a, **kw: None)
    script = _compose(monkeypatch, in_run_commit=True)
    stringify = _RELAY_AGENT_JS.replace("  return JSON.parse(", "  const _r = JSON.parse(").replace(
        "};\n", "  return { fast: String(_r.fast), verify: JSON.stringify(_r.verify), error: String(_r.error ?? null) };\n};\n", 1
    )
    out = _drive_verify(script, judged=False, engine_js=stringify)
    assert len(out["relayCalls"]) == 1
    assert [i["status"] for i in out["verify"]["items"]] == ["met"]
    assert "xs verdict op failed" not in out["verify"]["items"][0].get("evidence", "")


@pytest.mark.spawns_process
def test_xs_zero_doc_verify_with_engine_op_bound_never_relays(monkeypatch):
    monkeypatch.setattr(ask_compose, "_criterion_judge_brief", lambda *a, **kw: None)
    script = _compose(monkeypatch, in_run_commit=True)
    out = _drive_verify(
        script,
        judged=False,
        engine_js=_REAL_OP_JS + "const _relayCalls = []; const agent = async () => { _relayCalls.push({}); return null; };\n",
    )
    assert [i["status"] for i in out["verify"]["items"]] == ["met"]
    assert out["relayCalls"] == []


@pytest.mark.spawns_process
def test_xs_relay_prompt_shell_escapes_an_apostrophe_in_the_params(monkeypatch):
    monkeypatch.setattr(ask_compose, "_criterion_judge_brief", lambda *a, **kw: None)
    script = _compose(monkeypatch, in_run_commit=True)
    unquote = (
        "  const m = /xs_verify_verdict ('(?:[^']|'\\\\'')*')/.exec(String(prompt));\n"
        "  if (!m) throw new Error('relay prompt carries no quoted params');\n"
        "  const _raw = m[1].slice(1, -1).replaceAll(\"'\\\\''\", \"'\");\n"
        "  const _parsed = JSON.parse(_raw);\n"
        "  return { fast: true, verify: { all_of_pm_ask: true, conflicts: [], late_rows: [], "
        "items: [{ id: 'R1', status: 'met', observed: String(_parsed.missing) }] } };\n"
        "};\n"
    )
    engine_js = (
        "const engineOp = undefined;\n"
        "const _relayCalls = [];\n"
        "const agent = async (prompt, opts) => {\n"
        "  _relayCalls.push({ prompt: String(prompt), opts });\n" + unquote
    )
    out = _drive_verify(script, judged=False, engine_js=engine_js, v_missing="it's a gap")
    assert "xs verdict op failed" not in out["verify"]["items"][0].get("evidence", "")
    assert out["verify"]["items"][0]["observed"] == "it's a gap"
    assert "it'\\''s a gap" in out["relayCalls"][0]["prompt"]


_VERDICT = (
    "{ all_of_pm_ask: true, conflicts: [], late_rows: [], "
    "items: [{ id: 'R1', status: 'met', observed: 'ok' }] }"
)


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "reply_js, expect_met",
    [
        (f"({{ fast: true, verify: {_VERDICT} }})", True),
        (f"({{ fast: 'true', verify: JSON.stringify({_VERDICT}) }})", True),
        (f"({{ fast: true, verify: JSON.stringify({_VERDICT}) }})", True),
        ("({ fast: 'true', verify: '{not json' })", False),
        ("({ fast: 'false', verify: " + _VERDICT + " })", False),
        ("({ error: 'no verdict here' })", False),
        ("null", False),
    ],
)
def test_xs_verdict_reply_shapes_typed_string_and_missing(monkeypatch, reply_js, expect_met):
    monkeypatch.setattr(ask_compose, "_criterion_judge_brief", lambda *a, **kw: None)
    script = _compose(monkeypatch, in_run_commit=True)
    engine_js = f"const engineOp = undefined;\nconst agent = async () => {reply_js};\n"
    out = _drive_verify(script, judged=False, engine_js=engine_js)
    assert out["vAskCalls"] == 0
    if expect_met:
        assert [i["status"] for i in out["verify"]["items"]] == ["met"]
        assert out["halted"] is None
    else:
        assert out["verify"] is None
        assert out["halted"]["xs_verdict_op_failed"] is True
        assert out["halted"]["items"] == []
