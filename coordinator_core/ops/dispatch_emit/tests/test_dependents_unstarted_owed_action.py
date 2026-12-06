"""The owed-action detail and holder fingerprint helpers of a dependents_unstarted halt."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.win_portability import no_console_creationflags

_ROW = {"id": "C4", "status": "open", "writes": ["b.py", "a.py"]}
_ENTRY = {"recorded_at": "2026-11-11T01:00:00Z", "text": "ran", "commit": "a" * 40}


def _na(**kw):
    return ac.dependents_unstarted_refire_next_action("C3 held by C4", run_id="r1", sizing_rel="s.yaml", **kw)


def test_helpers_owed_detail_names_act_and_em_discharge():
    detail = _na(owed={"C4": "EM: run the slot act"})["detail"]
    assert "C4: EM: run the slot act" in detail
    assert "em-discharge C4" in detail


def test_helpers_no_owed_keeps_accept_partial_detail():
    detail = _na()["detail"]
    assert "accept_partial" in detail
    assert "em-discharge" not in detail


def test_helpers_fingerprint_stable_and_writes_order_independent():
    fp = ac.holder_fingerprint(_ROW, None, None)
    assert fp == ac.holder_fingerprint({**_ROW, "writes": ["a.py", "b.py"]}, None, None)
    assert len(fp) == 64


def test_helpers_fingerprint_changes_on_status_discharge_landed_writes():
    base = ac.holder_fingerprint(_ROW, None, None)
    assert ac.holder_fingerprint({**_ROW, "status": "done"}, None, None) != base
    assert ac.holder_fingerprint(_ROW, _ENTRY, None) != base
    assert ac.holder_fingerprint(_ROW, None, "b" * 40) != base
    assert ac.holder_fingerprint({**_ROW, "writes": ["a.py"]}, None, None) != base


def test_helpers_fingerprint_ignores_evidence_count():
    base = ac.holder_fingerprint(_ROW, None, None)
    assert ac.holder_fingerprint({**_ROW, "evidence": [{"text": "x"}, {"text": "y"}]}, None, None) == base


def test_helpers_field_name():
    assert ac.HOLDER_FINGERPRINT_FIELD == "holder_fingerprint"


_PLAN_ROWS = """- id: C4
  title: hair match
  change_kind: code-edit
  surface: pkg/a.py
  writes: [pkg/a.py]
  agent_type: coordinator:executor
  acceptance: "code lands. EM slot run: `pwsh scripts/run-slot.ps1 -Case hairmatch` reports PASS."
  body: |
    Build it.
- id: C3
  title: consumer
  change_kind: code-edit
  surface: pkg/b.py
  writes: [pkg/b.py]
  agent_type: coordinator:executor
  acceptance: "tests pass."
  body: |
    Consume it.
"""
_PLAN_TEXT = f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{_PLAN_ROWS}```\n"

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
%(helper)s
  const run = (id, reply) => async () => reply ?? ('DONE: ' + id);
  const _rows = {};
  _rows.C4 = _runRow('C4', [], null, run('C4', 'PARTIAL: code landed'));
  _rows.C3 = _runRow('C3', [_rows.C4], null, run('C3'));
  for (const id of Object.keys(_rows)) await _rows[id];
  const _reason = _heldDependentsReason();
  if (_reason) { _halted = _reason; _haltedByHold = true; }
%(record)s
  console.log(JSON.stringify({ reason: _reason, halted: _halted }));
})();
"""


def _go(seed):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = _HARNESS % {
        "helper": emit._run_row_helper_js(holder_seed=seed),
        "record": emit._held_halt_record_js(),
    }
    proc = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_seed_names_executor_row_with_em_run_half_and_its_fingerprint():
    seed = emit._holder_owed_seed(_PLAN_TEXT, None, None)
    assert set(seed) == {"C4"}
    assert "pwsh scripts/run-slot.ps1 -Case hairmatch" in seed["C4"]["act"]
    row = {"id": "C4", "status": None, "disposition": None, "writes": ["pkg/a.py"]}
    assert seed["C4"]["fingerprint"] == ac.holder_fingerprint({**row}, None, None)


def test_halt_reason_names_holder_owed_act_and_em_discharge():
    seed = emit._holder_owed_seed(_PLAN_TEXT, None, None)
    out = _go(seed)
    assert "held by C4 (owes: run pwsh scripts/run-slot.ps1 -Case hairmatch after the code lands; em-discharge C4)" in out["reason"]
    na = out["halted"]["next_action"]
    assert "pwsh scripts/run-slot.ps1 -Case hairmatch" in na
    assert "em-discharge C4" in na


def test_halt_object_carries_holder_fingerprint_for_each_owed_holder():
    seed = emit._holder_owed_seed(_PLAN_TEXT, None, None)
    out = _go(seed)
    assert out["halted"][ac.HOLDER_FINGERPRINT_FIELD] == {"C4": seed["C4"]["fingerprint"]}


def test_unowed_holder_keeps_the_bare_reason_and_no_fingerprint():
    out = _go({})
    assert out["reason"] == "dependents unstarted: C3 (held by C4); C4: code landed"
    assert ac.HOLDER_FINGERPRINT_FIELD not in out["halted"]
    assert "accept_partial" in out["halted"]["next_action"]
