"""A stop-rule BLOCKED row holds only the rows that declare a dependency on it; the run still ends halted naming it."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from coordinator_core.win_portability import no_console_creationflags

_STOP = "BLOCKED: cannot proceed\nSTOP-RULE-FIRED: rule_id=r1 | threshold=t | observed=o"

_HARNESS = r"""
(async () => {
  const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [],
    _notStarted = [], _verifications = [], _landed = {}, _rowFailMeta = {}, _stoppedText = {};
  const _gateOwed = {}, _chunkReason = {};
  let _halted = null;
  const _rowPlan = %(plans)s;
  const _planHeld = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {};
  const agent = () => { throw new Error('no agent'); };
  const log = () => {};%(helper)s
  const calls = [];
  const run = (id, reply) => async () => { calls.push(id); if (reply === 'THROW') throw new Error('boom'); return reply ?? ('DONE: ' + id); };
  const _rows = {};
  _rows.A = _runRow('A', [], null, run('A', %(a_reply)s));
  %(b_row)s
  await _rows.A;
  _rows.C = _runRow('C', [], null, run('C'));
  for (const id of Object.keys(_rows)) await _rows[id];
  const haltedInLoop = _halted;
%(post)s
  console.log(JSON.stringify({
    calls, haltedInLoop, halted: _halted, chunkReason: _chunkReason, heldBy: _heldBy,
    plans: [..._haltedPlans], planReasons: Object.fromEntries(_haltedPlanReasons), stoppedBy: _stoppedBy,
    heldReason: _heldDependentsReason(),
  }));
})();
"""


def _go(a_reply: str, *, plans: str = "{}", with_b: bool = True) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    helper = emit._run_row_helper_js(accepted_seed={})
    program = _HARNESS % {
        "helper": helper, "plans": plans, "a_reply": json.dumps(a_reply),
        "b_row": "_rows.B = _runRow('B', [_rows.A], null, run('B'));" if with_b else "",
        "post": emit._STOP_RULE_RUN_HALT_JS,
    }
    proc = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_blocked_row_holds_its_dependent_and_dispatches_the_independent_row() -> None:
    out = _go(_STOP)
    assert out["haltedInLoop"] is None
    assert "C" in out["calls"] and "B" not in out["calls"]
    assert out["chunkReason"]["B"] == "held: dependency A did not finish DONE"
    assert out["heldBy"] == {"B": "A"}
    assert out["stoppedBy"] == ["A"]


def test_run_still_ends_halted_naming_the_blocked_row() -> None:
    assert _go(_STOP)["halted"] == "A"


def test_blocked_row_with_no_dependents_still_ends_halted_naming_it() -> None:
    out = _go(_STOP, with_b=False)
    assert out["haltedInLoop"] is None and out["halted"] == "A"
    assert out["heldBy"] == {} and out["heldReason"] is None
    assert "C" in out["calls"]


def test_a_planned_stop_rule_row_records_its_plan_after_the_loop_not_during_it() -> None:
    out = _go(_STOP, plans="{A: 'docs/plans/p1.md', B: 'docs/plans/p1.md', C: 'docs/plans/p1.md'}")
    assert "C" in out["calls"] and "B" not in out["calls"]
    assert out["chunkReason"]["B"] == "held: dependency A did not finish DONE"
    assert out["plans"] == ["docs/plans/p1.md"] and out["planReasons"] == {"docs/plans/p1.md": "A"}
    assert out["halted"] is None


def test_an_executor_error_row_still_halts_the_run_while_it_runs() -> None:
    out = _go("THROW")
    assert out["haltedInLoop"] is not None and "executor error on row A" in out["haltedInLoop"]
    assert "C" not in out["calls"]


def test_a_row_local_block_is_not_a_stop() -> None:
    out = _go("BLOCKED: wrong scope\nROW-LOCAL-BLOCK: some/path.py")
    assert out["stoppedBy"] == [] and out["halted"] is None and "C" in out["calls"]


def test_composed_script_halts_the_run_before_the_held_dependents_line_and_review_blocks() -> None:
    rows = [
        [WaveRow(id="A", title="a", surface="s", writes=["a.py"], reads=[], depends_on=[], body="")],
        [
            WaveRow(id="B", title="b", surface="s", writes=["b.py"], reads=[], depends_on=["A"], body=""),
            WaveRow(id="C", title="c", surface="s", writes=["c.py"], reads=[], depends_on=[], body=""),
        ],
    ]
    script = emit.compose_script(rows, name="n", description="d", plan_path="docs/plans/example.md", **REVIEW_KW)
    loop = script.split("async function _runRowInner(", 1)[1].split("_stoppedBy.push(id);", 1)[1].split("incomplete && _BG_REFUSAL_RE", 1)[0]
    assert "_haltedPlans.add(plan);" in loop and "_rowFailed && plan" in loop and "_halted = _haltWhy" not in loop
    post = script.index(emit._STOP_RULE_RUN_HALT_JS)
    held = script.index("const _r = _heldDependentsReason();")
    assert post < held
    assert held < script.index("if (!_halted || _haltedByHold) {")
