"""A guard-denied verification command is booked owed beneath a PARTIAL and releases dependents; BLOCKED and a bare PARTIAL still hold; the row brief names the line."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from coordinator_core.win_portability import no_console_creationflags

_HARNESS = r"""
(async () => {
  const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [],
    _notStarted = [], _verifications = [], _landed = {};
  const _gateOwed = {}, _chunkReason = {};
  let _halted = null, _haltedByHold = false;
  const _rowPlan = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {};
  const _runId = 'run-1', _sizingRel = 's.yaml';
  const agent = () => { throw new Error('no agent'); };
  const log = () => {};
%(helper)s
  const run = (id, reply) => async () => reply;
  const _rows = {};
  _rows.B = _runRow('B', [], null, run('B', %(reply)s));
  _rows.D = _runRow('D', [_rows.B], null, run('D', 'DONE: D'));
  for (const id of Object.keys(_rows)) await _rows[id];
  const _reason = _heldDependentsReason();
  if (_reason) { _halted = _reason; _haltedByHold = true; }
%(record)s
  console.log(JSON.stringify({
    notStarted: _notStarted, incomplete: _incompleteChunks, owed: _gateOwed, reason: _reason,
    halted: _halted,
  }));
})();
"""


def _go(reply: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = _HARNESS % {
        "helper": emit._run_row_helper_js(),
        "record": emit._held_halt_record_js(),
        "reply": json.dumps(reply),
    }
    proc = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


_DENIED = "gate-blocker: guard-denied: pnpm vitest run a.test.ts (guard-heavy-command-admission)"


def test_partial_with_guard_denied_line_books_the_command_and_releases_dependent():
    out = _go(f"PARTIAL: source done\n{_DENIED}\n")
    assert out["notStarted"] == []
    assert out["incomplete"] == []
    assert out["owed"]["B"].startswith("gate-blocker: guard-denied:")


def test_partial_without_the_line_holds_dependent():
    out = _go("PARTIAL: vitest was refused by the guard")
    assert out["notStarted"] == ["D"]
    assert "dependents unstarted" in out["reason"]


def test_blocked_with_the_line_holds_dependent():
    out = _go(f"BLOCKED: build refused\n{_DENIED}\n")
    assert out["notStarted"] == ["D"]
    assert out["owed"] == {}


def _row(body: str) -> WaveRow:
    return WaveRow(id="C1", title="t", surface="s", writes=["a/b.py"], reads=[], depends_on=[], body=body)


def test_a_row_naming_a_guarded_verification_is_told_to_book_a_denied_command():
    clause = emit._GUARD_DENIED_VERIFICATION_CLAUSE
    assert "gate-blocker: guard-denied: <command> (<guard>): <deny text>" in clause and "PARTIAL" in clause
    for body in ("acceptance: `pnpm vitest run a.test.ts` passes", "acceptance: tsc -p . is clean", "the plugin build succeeds"):
        assert clause in emit._row_return_contract(_row(body), "docs/plans/p.md"), body


def test_a_row_naming_no_guarded_verification_pays_no_brief_bytes():
    assert emit._GUARD_DENIED_VERIFICATION_CLAUSE not in emit._row_return_contract(_row("edit the parser"), "docs/plans/p.md")
