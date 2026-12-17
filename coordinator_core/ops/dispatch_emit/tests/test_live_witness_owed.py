"""A PARTIAL row owing a live or installed check releases dependents that do not need it, and still holds those that do."""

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
  let _halted = null;
  const _rowPlan = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {};
  const agent = () => { throw new Error('no agent'); };
%(helper)s
  const calls = [];
  const run = (id, reply) => async () => { calls.push(id); return reply ?? ('DONE: ' + id); };
  const _rows = {};
  _rows.A = _runRow('A', [], null, run('A', %(reply)s));
  _rows.B = _runRow('B', [_rows.A], null, run('B'));
  for (const id of Object.keys(_rows)) await _rows[id];
  console.log(JSON.stringify({ calls, owed: _gateOwed }));
})();
"""
_REPLY = "PARTIAL: r.md\ngate-blocker: guard-denied: installed CLI replay (live-witness)"


def _go(b_title, b_body=""):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    rows = [WaveRow("A", "a", "s", ("a.py",), [], [], body=""), WaveRow("B", b_title, "s", ("b.py",), [], [], body=b_body)]
    owners = emit.owner_seed_with_footprints(rows, {})
    script = _HARNESS % {"helper": emit._run_row_helper_js(owner_rows=owners), "reply": json.dumps(_REPLY)}
    proc = subprocess.run([node, "-"], input=script, capture_output=True, text=True, encoding="utf-8",
                          timeout=60, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_independent_dependent_starts_and_check_stays_owed():
    out = _go("write docs")
    assert out["calls"] == ["A", "B"] and "A" in out["owed"]


def test_dependent_needing_the_live_result_still_waits():
    assert _go("report", "assert the live launch result")["calls"] == ["A"]
    assert _go("Live replay report")["calls"] == ["A"]


def test_brief_teaches_the_marker_only_for_live_rows():
    live = WaveRow("C1", "installed CLI replay", "s", ("a.py",), [], [], body="")
    plain = WaveRow("C2", "edit", "s", ("a.py",), [], [], body="")
    assert emit._names_live_witness(live) and not emit._names_live_witness(plain)
    assert "(live-witness)" in emit._LIVE_WITNESS_OWED_CLAUSE
