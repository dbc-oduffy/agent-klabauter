"""A row refused by the harness background-session isolation guard halts typed, on both routes, and never reads as dependents_unstarted."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, bg_isolation, emit
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.emit import compose_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from coordinator_core.session.record_homes import record_path
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_MEMO = (
    'Write to .coordinator-local/subagent-share/dispatch-reports/p/W1.md was refused with "This subagent\'s '
    'parent bg session hasn\'t isolated yet, so writes to the shared checkout are blocked. Re-spawn with isolation: worktree..."'
)
_C5 = (
    "This subagent's parent bg session hasn't isolated yet, so writes to the shared checkout are blocked. "
    'Re-spawn this agent with `isolation: "worktree"`'
)
_REFUSED = f"BLOCKED: C1\n{_MEMO}"

_HARNESS = r"""
(async () => {
  const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [],
    _notStarted = [], _verifications = [], _landed = {};
  const _gateOwed = {}, _chunkReason = {};
  let _halted = null, _haltedByHold = false;
  const _sizingRel = 's.yaml', _runId = 'r';
  const _rowPlan = {}, _stoppedText = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {};
  const agent = () => { throw new Error('no agent'); };
%(helper)s
  const calls = [];
  const run = (id, reply) => async () => { calls.push(id); return reply ?? ('DONE: ' + id); };
  const _rows = {};
  %(rows)s
  for (const id of Object.keys(_rows)) await _rows[id];
  console.log(JSON.stringify({ calls, halted: _halted, held: _heldDependentsReason(), incomplete: _incompleteChunks,
    stoppedBy: _stoppedBy }));
})();
"""


def _node() -> str:
    node = shutil.which("node")
    assert node is not None, "node is required for the isolation-refusal tests"
    return node


def _go(rows: str) -> dict:
    proc = subprocess.run(
        [_node(), "-"], input=_HARNESS % {"helper": emit._run_row_helper_js(), "rows": rows},
        capture_output=True, text=True, encoding="utf-8", timeout=60, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _chain(reply: str) -> dict:
    return _go(
        f"_rows.C1 = _runRow('C1', [], null, run('C1', {json.dumps(reply)}));"
        "_rows.C9 = _runRow('C9', [_rows.C1], null, run('C9'));"
        "_rows.C6 = _runRow('C6', [_rows.C9], null, run('C6'));"
    )


@pytest.mark.parametrize("text", [_MEMO, _C5, _MEMO.replace("'", "\u2019")])
def test_a_blocked_reply_with_the_refusal_halts_typed_and_starts_no_dependent(text: str) -> None:
    out = _chain(f"BLOCKED: C1\n{text}")
    assert out["halted"]["halted"] == bg_isolation.HALT_BG_ISOLATION_REFUSED
    assert out["halted"]["stopped_rows"] == ["C1"]
    assert out["halted"]["sizing"] == "s.yaml" and out["halted"]["run_id"] == "r"
    assert out["halted"]["next_action"] == bg_isolation.NEXT_ACTION
    assert "C1" in out["halted"]["reason"] and "isolation guard" in out["halted"]["reason"]
    assert out["calls"] == ["C1"]
    assert out["held"] is None


def test_the_reason_names_the_refused_path_the_token_gives() -> None:
    out = _chain("BLOCKED: C1\nBG-ISOLATION-REFUSED: src/a.py\nREPORT-INBAND:\nwork")
    assert out["halted"]["halted"] == "bg_isolation_refused"
    assert out["halted"]["reason"].endswith("on src/a.py")


def test_a_done_reply_quoting_the_refusal_and_an_inband_done_halt_nothing_and_release_dependents() -> None:
    for reply in (f"DONE: C1\n{_MEMO}", "DONE: C1\nREPORT-INBAND:\nthe full report"):
        out = _chain(reply)
        assert out["halted"] is None and out["held"] is None
        assert out["calls"] == ["C1", "C9", "C6"] and out["incomplete"] == []


def test_a_blocked_reply_without_the_refusal_still_gives_dependents_unstarted() -> None:
    out = _chain("BLOCKED: C1\nthe seam is missing")
    assert out["halted"] is None
    assert out["held"].startswith("dependents unstarted: C9")
    assert out["calls"] == ["C1"]


def test_an_inband_done_report_quoting_status_lines_stays_done() -> None:
    out = _chain("DONE: C1\nREPORT-INBAND:\nBLOCKED: the old attempt\nstatus: PARTIAL\nSTOP-RULE-FIRED: quoted")
    assert out["incomplete"] == [] and out["stoppedBy"] == [] and out["halted"] is None
    assert out["calls"] == ["C1", "C9", "C6"]


def test_a_stop_rule_reply_settling_after_a_refused_row_leaves_the_halt_typed() -> None:
    out = _go(
        f"_rows.C1 = _runRow('C1', [], null, run('C1', {json.dumps(_REFUSED)}));"
        "_rows.C2 = _runRow('C2', [_rows.C1], null, run('C2', 'BLOCKED: C2\\nSTOP-RULE-FIRED: seam'));"
        "_rows.C3 = _runRow('C3', [], null, run('C3', 'BLOCKED: C3\\nSTOP-RULE-FIRED: seam'));"
    )
    assert out["halted"]["halted"] == "bg_isolation_refused"
    assert out["halted"]["stopped_rows"][0] == "C1"


def test_a_second_refused_row_appends_to_the_first_halt() -> None:
    out = _go(
        f"_rows.C1 = _runRow('C1', [], null, run('C1', {json.dumps(_REFUSED)}));"
        f"_rows.C2 = _runRow('C2', [], null, run('C2', {json.dumps(_REFUSED)}));"
    )
    assert out["halted"]["stopped_rows"] == ["C1", "C2"]
    assert out["halted"]["reason"].startswith("row C1 ")


_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _ask_script(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        in_run_commit=True, **REVIEW_KW,
    )


def _emit_script() -> str:
    row = WaveRow(id="A", title="t", surface="s", writes=["a.py"], reads=[], depends_on=[], body="Spec: p.md (A)\nSummary: x.\n")
    return compose_script(
        [[row]], name="wf", description="d", plan_path=Path(record_path(".", "mise-inventory", "x.spine.md")).as_posix(),
        predispatch=False, review_specs=[], plan_context=None, **REVIEW_KW,
    )


def test_both_routes_compose_the_typed_halt_and_the_head_grading(monkeypatch: pytest.MonkeyPatch) -> None:
    for script in (_emit_script(), _ask_script(monkeypatch)):
        assert script.count("const _BG_REFUSAL_RE = ") == 1
        assert script.count("const _REFUSAL_RE = ") == 1
        assert '"bg_isolation_refused"' in script and "incomplete && _BG_REFUSAL_RE.test(_text)" in script
        assert "const _hd = _headOf(_text);" in script


def test_the_ask_route_keeps_inband_replies_and_passes_them_on_the_success_land(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _ask_script(monkeypatch)
    assert "_BG_REFUSAL_RE.test(jf)" in script
    assert script.count("_consumedReturns[") == 1
    assert "_consumedReturns = Object.assign({}, _stopRet, _consumedReturns);" in script
    assert script.count("consumed_returns: _consumedReturns") >= 2


_OPEN = "  let _stoppedRows = [];\n"
_CLOSE = "stopped_rows: _stoppedRows, "


def test_the_typed_halt_joins_the_stopped_rows_replies_to_the_consumed_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _ask_script(monkeypatch)
    start = script.rindex("\n  if (_halted && typeof _halted === 'object'", 0, script.index("const _bgRet = {};")) + 1
    wrap = script[start : script.index("\n", script.index(_CLOSE, start)) + 1]
    typed = {"halted": "bg_isolation_refused", "reason": "r", "stopped_rows": ["C1"]}
    prog = (
        "(async () => {\n"
        f"const _stoppedBy = ['C1']; const _haltedByHold = false; let _halted = {json.dumps(typed)}; let _consumedReturns = {{}};\n"
        f"const _rows = {{ C1: Promise.resolve({json.dumps(_REFUSED)}) }};\n"
        "const _sizingRel = 's.yaml', _runId = 'r';\n"
        + ask_compose._usage_limit_helper_js()
        + "\n" + wrap
        + "\nconsole.log(JSON.stringify({ halted: _halted, consumed: _consumedReturns }));\n})();"
    )
    proc = subprocess.run([_node(), "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=60, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.splitlines()[-1])
    assert out["halted"]["halted"] == "bg_isolation_refused" and out["halted"]["stopped_rows"] == ["C1"]
    assert out["consumed"] == {"C1": _REFUSED}
