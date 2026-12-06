"""An optional-measurement gap records an owed item and does not hold dependents; a required gap still holds."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import emit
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
    notStarted: _notStarted, incomplete: _incompleteChunks, owed: _owedMeasurements, reason: _reason,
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


def test_done_reply_with_owed_measurement_starts_dependent_and_records_it():
    out = _go("DONE: B\nOwed measurement: full benchmark not run\n")
    assert out["notStarted"] == []
    assert out["incomplete"] == []
    assert out["owed"] == {"B": "full benchmark not run"}
    assert out["reason"] is None


def test_partial_reply_with_owed_measurement_releases_dependent():
    out = _go("PARTIAL: baseline captured\nOwed measurement: full benchmark\n")
    assert out["notStarted"] == []
    assert out["incomplete"] == []
    assert out["owed"] == {"B": "full benchmark"}


def test_blocked_reply_naming_a_required_measurement_holds_dependent():
    out = _go("BLOCKED: required measurement missing\nOwed measurement: full benchmark\n")
    assert out["notStarted"] == ["D"]
    assert out["owed"] == {}
    assert "dependents unstarted" in out["reason"]


def test_blocked_reply_without_the_line_still_holds_dependent():
    out = _go("BLOCKED: cannot run")
    assert out["notStarted"] == ["D"]
    assert out["owed"] == {}


def test_return_contract_names_the_owed_measurement_line():
    assert "Owed measurement: <what>" in emit._OPTIONAL_MEASUREMENT_CLAUSE
    assert "never BLOCKED" in emit._OPTIONAL_MEASUREMENT_CLAUSE
