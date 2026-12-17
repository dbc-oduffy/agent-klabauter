"""A needs-dependent PARTIAL naming a met EM leg is re-judged, and the executor brief names the met leg."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit import halt_refire as hr
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from coordinator_core.ops.plan_tasks_mutate import evidence_sidecar_path
from coordinator_core.win_portability import no_console_creationflags

_HARNESS = r"""
(async () => {
  const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [],
    _notStarted = [], _verifications = [], _landed = {};
  const _gateOwed = {}, _chunkReason = {};
  let _halted = null, _haltedByHold = false;
  const _runId = 'r1', _sizingRel = 's.yaml';
  const _rowPlan = {};
  const _planHeld = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {};
  const agent = () => { throw new Error('no agent'); };
%(helper)s
  const calls = [];
  const run = (id, reply) => async () => { calls.push(id); return reply ?? ('DONE: ' + id); };
  const _rows = {};
  %(rows)s
  for (const id of Object.keys(_rows)) await _rows[id];
  if (!_halted) { const _r = _heldDependentsReason(); if (_r) { _halted = _r; _haltedByHold = true; } }
%(record)s
  if (typeof _halted === 'string') _halted = { halted: 'dependents_unstarted', reason: _halted, next_action: 'x' };
%(finaliser)s
  _refireNextAction();
  console.log(JSON.stringify({ calls, halted: _halted, reason: _chunkReason }));
})();
"""

_FINALISER = hr.refire_next_action_js(
    "'CALL'", "_halted.next_action", "_halted.halted", "(typeof _legacy === 'string' ? _legacy : null)"
)

_ROWS = (
    "_rows.C17 = _runRow('C17', [], null, run('C17', %s));"
    "_rows.C19 = _runRow('C19', [_rows.C17], null, run('C19'));"
    "_rows.C20 = _runRow('C20', [_rows.C17], null, run('C20'));"
)

_PARTIAL_EM_UBT = "PARTIAL: report.md\ngate-blocker: needs-dependent: EM UBT + automation"
_SEED_MET = {"met": ["G"], "closure": {"C17": ["G"]}}
_SEED_UNMET = {"met": [], "closure": {"C17": ["G"]}}


def _go(reply, seed):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = _HARNESS % {
        "helper": emit._run_row_helper_js(em_leg_met_seed=seed),
        "rows": _ROWS % json.dumps(reply),
        "record": emit._held_halt_record_js(),
        "finaliser": _FINALISER,
    }
    proc = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_partial_naming_free_text_with_every_closure_em_leg_met_is_rejudged_and_dependents_run():
    out = _go(_PARTIAL_EM_UBT, _SEED_MET)
    assert out["calls"] == ["C17", "C19", "C20"]
    assert out["halted"] is None
    assert out["reason"]["C17"].startswith("re-judged: needs-dependent names met EM leg G")


def test_partial_naming_the_met_em_leg_id_is_rejudged():
    out = _go("PARTIAL: report.md\ngate-blocker: needs-dependent: G", _SEED_MET)
    assert out["calls"] == ["C17", "C19", "C20"]
    assert out["halted"] is None


def test_unmet_em_leg_keeps_the_hold_and_halts_dependents_unstarted():
    out = _go(_PARTIAL_EM_UBT, _SEED_UNMET)
    assert out["calls"] == ["C17"]
    assert out["halted"]["halted"] == "dependents_unstarted"


def test_free_text_target_with_one_unmet_em_leg_in_the_closure_keeps_the_hold():
    out = _go(_PARTIAL_EM_UBT, {"met": ["G"], "closure": {"C17": ["G", "H"]}})
    assert out["calls"] == ["C17"]
    assert out["halted"]["halted"] == "dependents_unstarted"


def test_blocked_reply_is_never_rejudged():
    out = _go("BLOCKED: x\ngate-blocker: needs-dependent: EM UBT + automation", _SEED_MET)
    assert out["calls"] == ["C17"]
    assert out["halted"] is not None


def test_default_seed_leaves_the_gate_unchanged():
    out = _go(_PARTIAL_EM_UBT, None)
    assert out["calls"] == ["C17"]
    assert out["halted"]["halted"] == "dependents_unstarted"


_PLAN = """# Plan

## Tasks

```yaml plan-tasks
- id: G
  title: em leg
  change_kind: verification
  surface: scripts/run.ps1
  writes: []
  em_run: true
- id: C17
  title: dependent
  change_kind: doc-edit
  surface: docs/x/c17.md
  writes: [docs/x/c17.md]
  agent_type: coordinator:executor
  depends_on:
    - chunk: G
      gate_kind: output-consumption-runtime
```
"""


def _plan_with_evidence(tmp_path: Path, met: bool) -> Path:
    plan = tmp_path / "plan.md"
    plan.write_text(_PLAN, encoding="utf-8")
    if met:
        sidecar = {"rows": {"G": [{"recorded_at": "2026-12-11T10:00:00Z", "text": "22/22 pass"}]}}
        evidence_sidecar_path(plan).write_text(yaml.safe_dump(sidecar), encoding="utf-8")
    return plan


_C17 = WaveRow(
    id="C17", title="dependent", surface="docs/x/c17.md", writes=["docs/x/c17.md"], reads=[], depends_on=["G"]
)


def test_composed_prompt_carries_met_em_legs_block_naming_g(tmp_path):
    _plan_with_evidence(tmp_path, met=True)
    context = emit.derive_plan_context(_PLAN, fallback_title="plan", repo_root=tmp_path.as_posix(), plan_path="plan.md")
    prompt = emit._row_prompt(_C17, "plan.md", context)
    assert "## Met EM legs" in prompt
    assert "G: MET" in prompt and "22/22 pass" in prompt


def test_prompt_without_evidence_carries_no_met_block(tmp_path):
    _plan_with_evidence(tmp_path, met=False)
    context = emit.derive_plan_context(_PLAN, fallback_title="plan", repo_root=tmp_path.as_posix(), plan_path="plan.md")
    assert "## Met EM legs" not in emit._row_prompt(_C17, "plan.md", context)


def test_seed_names_met_leg_and_holder_closure(tmp_path):
    _plan_with_evidence(tmp_path, met=True)
    seed = emit._em_leg_met_seed(_PLAN, "plan.md", tmp_path)
    assert seed == {"met": ["G"], "closure": {"C17": ["G"]}}
    assert emit._em_leg_met_seed(_PLAN, None, tmp_path) == {"met": [], "closure": {}}
