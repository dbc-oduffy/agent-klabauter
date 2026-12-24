"""The ask script places an executor row and a falsifier reviewer row through `agent_leg_remote` inside the row's own agent: no placement leg of its own."""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, script_minify, script_rename
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root
from coordinator_core.win_portability import no_console_creationflags

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PLUGIN_ROOT = resolve_plugin_root()
_PLACE = ask_compose._placed_leg_js("ask-x-1", "/fixture/repo", "/fixture/repo/state/run/ask-x-1")


def _node_run(body: str) -> list:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = (
        "let agentCalls = 0;\n"
        "const agent = async () => { agentCalls++; return null; };\n"
        f"(async () => {{\n{_PLACE}\n{body}\n}})().catch((e) => {{ console.log(JSON.stringify({{ threw: String(e) }})); }});\n"
    )
    out = subprocess.run([node, "-"], input=program, capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert out.returncode == 0, out.stderr
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def _argv_of(prefix: str) -> list[str]:
    token = re.search(r"--argv ([A-Za-z0-9_-]+)", prefix).group(1)
    return json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8"))


_ROW = "const r = { id: 'C5', brief_path: 'scratch/b.md', model: 'sonnet', writes: ['a.py', 'b dir/c.py'] };\n"
_PREFIX_OF = "const prefixOf = async (leg, extra) => { let got = null; await _placeLeg(leg, extra, (p) => { got = p; return 'LOCAL'; }); return got; };\n"


def test_the_placer_hands_the_row_agent_a_prefix_and_spawns_no_agent_of_its_own():
    out = _node_run(
        _ROW + "let seen = null;\n"
        "const res = await _placeLeg('executor', '', (p) => { seen = p; return 'LOCAL'; });\n"
        "console.log(JSON.stringify({ res, n: agentCalls, prefix: seen }));"
    )[0]
    assert out["res"] == "LOCAL" and out["n"] == 0
    cmd = out["prefix"]
    assert _argv_of(cmd) == [
        "--leg", "executor", "--run-id", "ask-x-1", "--repo-root", "/fixture/repo",
        "--out", "/fixture/repo/state/run/ask-x-1/executor-C5.result.json",
        "--prompt-file", "scratch/b.md", "--model", "sonnet", "--writes", "a.py", "b dir/c.py",
    ]


def test_the_prefix_returns_a_matching_placed_reply_and_otherwise_does_the_brief():
    out = _node_run(_ROW + _PREFIX_OF + "console.log(JSON.stringify({ p: await prefixOf('executor', '') }));")[0]["p"]
    assert "`placed: true`" in out and "`leg` equal to `executor`" in out
    assert "`out` equal to `/fixture/repo/state/run/ask-x-1/executor-C5.result.json`" in out
    assert "your whole result is that `reply`, returned unchanged" in out
    assert "disregard the command and do the brief below as written" in out
    assert out.endswith("\n\n----\n\n")


def test_a_review_leg_names_its_schema_and_takes_no_writes():
    out = _node_run(_ROW + _PREFIX_OF + "console.log(JSON.stringify({ p: await prefixOf('review', ['--schema-name', 'falsifier_integrity_result']) }));")[0]["p"]
    argv = _argv_of(out)
    assert argv[:2] == ["--leg", "review"] and "--writes" not in argv
    assert argv[-2:] == ["--schema-name", "falsifier_integrity_result"]


def test_a_row_with_no_brief_path_gets_the_not_placeable_line_and_no_command():
    out = _node_run(
        "const r = { id: 'C5', model: 'sonnet', writes: ['a.py'] };\n" + _PREFIX_OF
        + "console.log(JSON.stringify({ p: await prefixOf('executor', '') }));"
    )[0]["p"]
    assert out.startswith("remote placement: not placeable (no brief_path); do the brief below")
    assert "agent_leg_remote" not in out and "--prompt-file" not in out


def test_a_local_call_failure_propagates_unchanged():
    out = _node_run(_ROW + "await _placeLeg('executor', '', () => { throw new Error('usage limit reached'); });")
    assert out[0]["threw"].endswith("usage limit reached")


def test_the_prefix_says_the_command_exit_status_is_never_the_row_result():
    out = _node_run(_ROW + _PREFIX_OF + "console.log(JSON.stringify({ p: await prefixOf('executor', '') }));")[0]["p"]
    assert "exit status, nonzero included, is never your result" in out


def test_a_local_call_error_carrying_a_done_status_line_settles_as_that_reply():
    out = _node_run(
        _ROW + "const res = await _placeLeg('executor', '', () => { throw new Error('Exit code 2\\nsyntax error near `&\\'\\nDONE: x.py'); });\n"
        "console.log(JSON.stringify({ res }));"
    )
    assert out[0]["res"].endswith("DONE: x.py")


def test_a_local_call_error_with_no_status_line_still_propagates():
    out = _node_run(_ROW + "await _placeLeg('executor', '', () => { throw new Error('Exit code 2 syntax error'); });")
    assert out[0]["threw"].endswith("Exit code 2 syntax error")


_RUN_ROW_HARNESS = r"""
(async () => {
  const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [],
    _notStarted = [], _verifications = [], _landed = {};
  const _gateOwed = {}, _chunkReason = {}, _planHeld = {}, _stoppedText = {};
  let _halted = null;
  const _rowPlan = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {};
  const agent = () => { throw new Error('no agent'); };
%(helper)s
%(place)s
  const replyC1 = %(reply)s;
  const dispatched = [];
  const _rows = {};
  const r = { id: 'C1', brief_path: 'scratch/b.md', model: 'sonnet', writes: ['a.py'] };
  _rows.C1 = _runRow('C1', [], null, () => _placeLeg('executor', '', async () => {
    if (%(throws)s) throw new Error(replyC1);
    return replyC1;
  }));
  _rows.C2 = _runRow('C2', [_rows.C1], null, async () => { dispatched.push('C2'); return 'DONE: y'; });
  await Promise.all([_rows.C1, _rows.C2]);
  console.log(JSON.stringify({ dispatched, halted: _halted, notStarted: _notStarted, stoppedBy: _stoppedBy,
    incomplete: _incompleteChunks }));
})();
"""
_EXIT2_DONE = "Exit code 2\nbash: syntax error near unexpected token `&'\nbash: `& 'python.exe' 'run.py'`\nDONE: coordinator_core/x.py"
_EXIT2_PARTIAL = "Exit code 2\nbash: syntax error near unexpected token `&'\nPARTIAL: the brief half done"


def _run_row(reply: str, throws: bool) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = _RUN_ROW_HARNESS % {
        "helper": emit._run_row_helper_js(), "place": _PLACE, "reply": json.dumps(reply),
        "throws": "true" if throws else "false",
    }
    out = subprocess.run([node, "-"], input=program, capture_output=True, text=True, encoding="utf-8", timeout=60, **no_console_creationflags())
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize("throws", [False, True])
def test_a_done_reply_with_the_placement_exit_2_output_settles_done_and_starts_dependents(throws):
    out = _run_row(_EXIT2_DONE, throws)
    assert out["dispatched"] == ["C2"]
    assert out["halted"] is None and out["notStarted"] == [] and out["incomplete"] == [] and out["stoppedBy"] == []


@pytest.mark.parametrize("throws", [False, True])
def test_a_partial_reply_with_the_placement_exit_2_output_stays_partial(throws):
    out = _run_row(_EXIT2_PARTIAL, throws)
    assert out["incomplete"] == ["C1"]


@pytest.fixture(scope="module")
def script() -> str:
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    mp = pytest.MonkeyPatch()
    mp.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    mp.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    # The oracle reads the script by its source spelling.
    mp.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    mp.setattr(script_minify, "minify_code", lambda script, _protected: script)
    try:
        return ask_compose.compose_ask_script(
            repo_root=str(_REPO_ROOT), prompt="probe ask", sizing_rel=None, run_id="ask-probe-000000", session_id="probe",
            **REVIEW_KW,
        )
    finally:
        mp.undo()


def test_the_composed_ask_defines_the_placer_inside_the_launcher_and_wraps_both_legs(script):
    assert script.count("const _placeLeg = async (leg, extra, localCall, again) =>") == 1
    assert script.index("const _launchRow =") < script.index("const _placeLeg =")
    assert (
        "_placeLeg('executor', '', (_p) => agent(_gate.arm === 'xs' ? _xsRowPrompt(r, _p) : _p + _rowPrompt(r),"
        in script
    )
    assert "_placeLeg('review', ['--schema-name', 'falsifier_integrity_result'], (_p) => agent(_p + " in script
    assert "agent_leg_remote --argv '" in script


def test_the_composed_ask_has_no_placement_leg_and_the_executor_label_stays_work(script):
    assert "label: 'place-'" not in script and "_PLACED_SCHEMA" not in script
    assert "label: " + ask_compose._lit(ask_compose.build_work_label("")) + " + r.id" in script


def test_only_the_default_row_arm_is_placed(script):
    assert "r.group && !_contOf[r.id] ? _groupRun(r) : _execRetryNull(r.id, () => _placeLeg('executor'" in script
    assert script.count("_placeLeg('executor'") == 1
    assert script.count("_placeLeg('review'") == 1
