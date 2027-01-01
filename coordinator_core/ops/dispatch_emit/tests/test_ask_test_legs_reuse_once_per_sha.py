"""The wave gate, the verify-tests leg and the acceptance leg ask `dispatch.test_result_reuse` before spawning a test-runner."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_OP = "dispatch.test_result_reuse"
_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_ROW = {
    "row_id": "C2", "register_rows": ["R1"], "argv": ["python", "-m", "pytest", "pkg/tests/test_x.py", "-q"],
    "command": "python -m pytest pkg/tests/test_x.py -q",
}


def _node() -> str:
    node = shutil.which("node")
    assert node is not None, "node is required: the legs are JS and a skip would pass the falsifier"
    return node


def _drive(harness: str) -> dict:
    out = subprocess.run(
        [_node(), "-"], input=harness, capture_output=True, text=True, timeout=30, check=True,
        **no_console_creationflags(),
    )
    return json.loads(out.stdout)


def _wave_run(reuse_reply: str, agent_reply: str = "{ status: 'pass', sidecar_path: 'a.md' }") -> dict:
    gate = ask_compose._wave_tests_green_js(None, repo_root=None, run_id="run-1")
    harness = (
        "const _runId = 'run-1'; const _runBase = 'b'.repeat(40); const REPO_ROOT = '/r'; const log = () => {}; let _halted = null;\n"
        "const _USAGE_LIMIT_RE = /nomatch/; const _errLimitText = () => null; const _haltOnUsageLimit = () => {};\n"
        "const _ROW_VERIFY_SCHEMA = {}; const _terminalTestsWanted = false; const _carried = []; const _landed = {};\n"
        "const _manifest = { wave_test_targets: { '1': ['pkg/tests/test_x.py'] } };\n"
        "const calls = { engine: [], agent: 0 };\n"
        f"const engineOp = async (op, params) => {{ calls.engine.push({{ op, params }}); return {reuse_reply}; }};\n"
        f"const agent = async () => {{ calls.agent += 1; return {agent_reply}; }};\n"
        f"{gate}\n"
        "(async () => {\n"
        "  const ok = await _waveTestsGreen(1, ['C2']);\n"
        "  process.stdout.write(JSON.stringify({ ok, calls, reds: _waveReds, withheld: _checkpointWithheld }));\n"
        "})();\n"
    )
    return _drive(harness)


def test_a_wave_reuse_hit_gates_green_and_spawns_no_test_runner():
    got = _wave_run("{ hit: true, result: { status: 'pass', reused: true } }")
    assert got["ok"] is True and got["calls"]["agent"] == 0
    assert got["calls"]["engine"][0]["op"] == _OP
    assert got["calls"]["engine"][0]["params"]["targets"] == ["pkg/tests/test_x.py"]
    assert got["reds"] == {}


def test_a_wave_reuse_hit_that_is_red_records_its_failing_ids_and_spawns_nothing():
    got = _wave_run("{ hit: true, result: { status: 'fail', reused: true, failing: ['pkg/tests/test_x.py::t'] } }")
    assert got["calls"]["agent"] == 0
    assert got["reds"]["1"]["ids"] == ["pkg/tests/test_x.py::t"]
    assert got["reds"]["1"]["status"] == "fail"


@pytest.mark.parametrize("reply", ["{ hit: false }", "null", "{ hit: true }", "{ hit: true, result: 'pass' }"])
def test_a_wave_miss_or_malformed_reply_still_spawns_the_test_runner(reply):
    got = _wave_run(reply)
    assert got["ok"] is True and got["calls"]["agent"] == 1


def test_a_wave_reuse_op_that_throws_falls_back_to_the_test_runner():
    got = _wave_run("(() => { throw new Error('no op'); })()")
    assert got["calls"]["agent"] == 1 and got["ok"] is True


def test_a_wave_run_without_engine_op_never_calls_it_and_spawns_the_agent():
    gate = ask_compose._wave_tests_green_js(None, repo_root=None, run_id="run-1")
    harness = (
        "const _runId = 'run-1'; const log = () => {}; const _USAGE_LIMIT_RE = /nomatch/; const _ROW_VERIFY_SCHEMA = {};\n"
        "const _errLimitText = () => null; const _haltOnUsageLimit = () => {}; const _terminalTestsWanted = false;\n"
        "const _carried = []; const _landed = {}; let n = 0;\n"
        "const _manifest = { wave_test_targets: { '1': ['pkg/tests/test_x.py'] } };\n"
        "const agent = async () => { n += 1; return { status: 'pass', sidecar_path: 'a.md' }; };\n"
        f"{gate}\n"
        "(async () => { const ok = await _waveTestsGreen(1, ['C2']); process.stdout.write(JSON.stringify({ ok, n })); })();\n"
    )
    assert _drive(harness) == {"ok": True, "n": 1}


_ACCEPT_STUB = "{ results: [{ row_id: 'C2', exit: 7, tail: 'agent ran' }] }"


def _accept_run(reuse_reply: str, row: dict = _ROW) -> dict:
    harness = (
        "const _runId = 'run-1'; const _runBase = 'b'.repeat(40); const REPO_ROOT = '/r'; const log = () => {}; const _USAGE_LIMIT_RE = /nomatch/;\n"
        "const calls = { engine: [], leg: 0 };\n"
        f"const engineOp = async (op, params) => {{ calls.engine.push({{ op, params }}); return {reuse_reply}; }};\n"
        f"const _stubLeg = async () => {{ calls.leg += 1; return {_ACCEPT_STUB}; }};\n"
        f"{ask_compose._acceptance_decls_js([row], '_stubLeg()')}\n"
        "(async () => {\n"
        "  await _runAcceptance();\n"
        "  process.stdout.write(JSON.stringify({ results: _acceptResults, calls }));\n"
        "})();\n"
    )
    return _drive(harness)


def test_an_acceptance_pytest_row_with_a_recorded_pass_runs_no_leg():
    got = _accept_run("{ hit: true, result: { status: 'pass', reused: true } }")
    assert got["calls"]["leg"] == 0
    assert got["results"][0]["exit"] == 0
    assert got["calls"]["engine"][0]["params"]["targets"] == ["pkg/tests/test_x.py"]


def test_an_acceptance_pytest_row_with_a_recorded_fail_reports_exit_1_and_runs_no_leg():
    got = _accept_run("{ hit: true, result: { status: 'fail', reused: true } }")
    assert got["calls"]["leg"] == 0 and got["results"][0]["exit"] == 1


@pytest.mark.parametrize("reply", ["{ hit: false }", "null"])
def test_an_acceptance_miss_runs_the_leg(reply):
    got = _accept_run(reply)
    assert got["calls"]["leg"] == 1 and got["results"][0]["exit"] == 7


@pytest.mark.parametrize(
    "argv",
    [["python", "-m", "pytest", "pkg/t.py", "-k", "x"], ["python", "scripts/check.py"], ["python", "-m", "pytest"]],
)
def test_an_acceptance_row_that_is_not_a_plain_pytest_target_never_consults_reuse(argv):
    got = _accept_run("{ hit: true, result: { status: 'pass', reused: true } }", {**_ROW, "argv": argv})
    assert got["calls"]["engine"] == [] and got["calls"]["leg"] == 1


def _compose() -> str:
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(ask_compose, "_known_arm", lambda *_: "xs")
        mp.setattr(ask_compose, "_acceptance_rows", lambda *_: [_ROW])
        return compose_ask_script(
            repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
            wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
            xs_minimal=False, **REVIEW_KW,
        )
    finally:
        mp.undo()


def test_the_composed_script_consults_reuse_in_the_wave_gate_and_the_verify_tests_leg(readable_compose):
    script = _compose()
    assert script.count(f"engineOp('{_OP}'") >= 2
    verify = script[script.index("const _runTests = async"):]
    assert f"engineOp('{_OP}'" in verify[: verify.index("_lateFoldTake(")]
    assert verify.index(f"engineOp('{_OP}'") < verify.index("engineOp('verify.host_test_leg'")
    assert re.search(r"if \(!r\) try \{\s+r = await agent\(", script)


def test_every_reuse_consult_passes_the_run_base_so_the_store_guard_is_two_sided(readable_compose):
    script = _compose()
    consults = re.findall(rf"engineOp\('{_OP}', \{{[^}}]*\}}", script)
    assert consults and all("base_sha: (_runBase || 'HEAD')" in c for c in consults)
