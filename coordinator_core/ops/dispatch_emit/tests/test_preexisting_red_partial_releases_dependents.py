"""A row PARTIAL only over a pre-existing / out-of-scope red releases its dependents and books the red gate-owed."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.emit import compose_script
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from coordinator_core.session.record_homes import record_path
from coordinator_core.win_portability import no_console_creationflags

from .conftest import REVIEW_KW

pytestmark = pytest.mark.spawns_process

_HARNESS = r"""
(async () => {
  const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [],
    _notStarted = [], _verifications = [], _landed = {};
  const _gateOwed = {}, _chunkReason = {};
  let _halted = null, _haltedByHold = false;
  const _rowPlan = {};
  const _planHeld = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {};
  const agent = () => { throw new Error('no agent'); };
%(helper)s
  const calls = [];
  const replies = %(replies)s;
  const run = (id) => async () => { calls.push(id); return replies[id] ?? ('DONE: ' + id); };
  const _rows = {};
  _rows.C1 = _runRow('C1', [], null, run('C1'));
  _rows.C3 = _runRow('C3', [], null, run('C3'));
  _rows.C4 = _runRow('C4', [], null, run('C4'));
  _rows.C2 = _runRow('C2', [_rows.C1], null, run('C2'));
  for (const id of Object.keys(_rows)) await _rows[id];
  console.log(JSON.stringify({
    calls, heldBy: _heldBy, reason: _heldDependentsReason(), owed: _gateOwed,
    incomplete: _incompleteChunks, blocked: _blockedChunks,
  }));
})();
"""

_PRE_EXISTING = (
    "PARTIAL: row work done, 55 tests passed\n"
    "One pre-existing failure (FIFA Stats missing-input preflight test) is outside this row's scope."
)


def _go(c1_reply):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        [node, "-"],
        input=_HARNESS % {"helper": emit._run_row_helper_js(), "replies": json.dumps({"C1": c1_reply})},
        capture_output=True, text=True, encoding="utf-8", timeout=60, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_partial_only_over_a_preexisting_red_starts_the_dependent_and_books_the_red():
    out = _go(_PRE_EXISTING)
    assert "C2" in out["calls"]
    assert out["heldBy"] == {} and out["reason"] is None
    assert out["incomplete"] == []
    assert out["owed"]["C1"].startswith("gate-blocker: outside-footprint: pre-existing red")
    assert "FIFA Stats" in out["owed"]["C1"]


@pytest.mark.parametrize("reply", [
    "PARTIAL: 2 tests fail\nOne pre-existing failure exists, and one in-scope failure remains in my own test.",
    "PARTIAL: tests fail\nThe failing test is not pre-existing; this row introduced it.",
    "BLOCKED: pre-existing failure outside the row's scope stops the row",
    "PARTIAL: half the edits landed, the rest is not done",
])
def test_a_red_that_is_in_scope_or_a_blocked_or_unexplained_partial_still_holds(reply):
    out = _go(reply)
    assert "C2" not in out["calls"]
    assert out["heldBy"] == {"C2": "C1"}
    assert "C1" not in out["owed"]


def test_the_default_emitted_script_carries_the_predicate():
    row = WaveRow(id="C1", title="t", surface="s", writes=["a.py"], reads=[], depends_on=[], body="Spec: p.md (C1)\n")
    script = compose_script(
        [[row]], name="wf", description="d",
        plan_path=Path(record_path(".", "mise-inventory", "x.spine.md")).as_posix(),
        predispatch=False, review_specs=[], **REVIEW_KW,
    )
    assert "function _preexistingRedOf(t)" in script
    assert "return _preexistingRedOf(t);" in script
