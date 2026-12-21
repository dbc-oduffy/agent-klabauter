"""met_em_legs, em_leg_closure and met_leg_block over a plan with an EM leg, a non-EM row and an evidence sidecar."""

from __future__ import annotations

from pathlib import Path

import re

import yaml

from coordinator_core.ops.dispatch_emit.em_leg_met import em_leg_closure, met_em_legs, met_leg_block
from coordinator_core.ops.plan_tasks_mutate import EM_DISCHARGE_KEY, evidence_sidecar_path
from coordinator_core.ops.plan_tasks_render import load_rows

_PLAN = """# Plan

## Tasks

```yaml plan-tasks
- id: G
  title: em leg
  change_kind: verification
  surface: scripts/run.ps1
  writes: []
  em_run: true
- id: H
  title: second em leg
  change_kind: verification
  surface: scripts/run2.ps1
  writes: []
  em_run: true
- id: N
  title: plain executor row
  change_kind: doc-edit
  surface: docs/x/n.md
  writes: [docs/x/n.md]
  agent_type: coordinator:executor
- id: C17
  title: dependent
  change_kind: doc-edit
  surface: docs/x/c17.md
  writes: [docs/x/c17.md]
  agent_type: coordinator:executor
  depends_on:
    - chunk: G
      gate_kind: output-consumption-runtime
    - chunk: N
      gate_kind: output-consumption-runtime
```
"""


def _setup(tmp_path: Path, sidecar: dict | None) -> Path:
    plan = tmp_path / "plan.md"
    plan.write_text(_PLAN, encoding="utf-8")
    if sidecar is not None:
        evidence_sidecar_path(plan).write_text(yaml.safe_dump(sidecar), encoding="utf-8")
    return plan


def _evidence(*texts: str) -> list:
    return [{"recorded_at": f"2026-12-11T10:0{i}:00Z", "text": t} for i, t in enumerate(texts)]


def test_met_for_em_leg_with_evidence_latest_entry(tmp_path):
    plan = _setup(tmp_path, {"rows": {"G": _evidence("first", "22/22 pass")}})
    met = met_em_legs(_PLAN, plan)
    assert met == {"G": {"recorded_at": "2026-12-11T10:01:00Z", "text": "22/22 pass"}}


def test_em_leg_without_evidence_and_non_em_row_with_evidence_omitted(tmp_path):
    plan = _setup(tmp_path, {"rows": {"N": _evidence("done"), "C17": _evidence("x")}})
    assert met_em_legs(_PLAN, plan) == {}


def test_missing_sidecar_and_garbage_inputs_never_raise(tmp_path):
    plan = _setup(tmp_path, None)
    assert met_em_legs(_PLAN, plan) == {}
    assert met_em_legs("no spine here", plan) == {}
    evidence_sidecar_path(plan).write_text(": : not yaml [", encoding="utf-8")
    assert met_em_legs(_PLAN, plan) == {}


def test_closing_discharge_counts_as_met(tmp_path):
    plan = _setup(
        tmp_path,
        {EM_DISCHARGE_KEY: {"H": {"recorded_at": "2026-12-11T11:00:00Z", "evidence": "ran it"}}},
    )
    assert met_em_legs(_PLAN, plan) == {"H": {"recorded_at": "2026-12-11T11:00:00Z", "text": "ran it"}}


def test_closure_returns_em_legs_in_spine_order():
    rows = load_rows(_PLAN).rows
    assert em_leg_closure(rows, "C17") == ["G"]
    assert em_leg_closure(rows, "G") == ["G"]
    assert em_leg_closure(rows, "N") == []


def test_block_names_met_leg_and_is_none_otherwise(tmp_path):
    rows = load_rows(_PLAN).rows
    met = {"G": {"recorded_at": "2026-12-11T10:01:00Z", "text": "22/22 pass"}}
    block = met_leg_block("C17", rows, met)
    assert block is not None
    assert block.startswith("## Met EM legs")
    assert re.search(r"G: MET - evidence recorded 2026-12-11T10:01:00Z \([^)]+ ago\): 22/22 pass\.", block)
    assert "do not return gate-blocker: needs-dependent" in block
    assert met_leg_block("C17", rows, {}) is None
    assert met_leg_block("N", rows, met) is None
    long = met_leg_block("C17", rows, {"G": {"recorded_at": "t", "text": "x" * 500}})
    assert "x" * 200 in long and "x" * 201 not in long


def test_a_latest_entry_marked_not_met_leaves_the_leg_open(tmp_path):
    red = {**_evidence("Measured red: 3 of 22 fail")[0], "met": False}
    plan = _setup(tmp_path, {"rows": {"G": [*_evidence("looks done"), red]}})
    assert met_em_legs(_PLAN, plan) == {}


def test_a_later_entry_closes_a_leg_once_marked_not_met(tmp_path):
    first, second = _evidence("red", "22/22 pass")
    plan = _setup(tmp_path, {"rows": {"G": [{**first, "met": False}, second]}})
    assert met_em_legs(_PLAN, plan)["G"]["text"] == "22/22 pass"


def test_a_closing_discharge_outranks_a_not_met_entry(tmp_path):
    plan = _setup(tmp_path, {
        "rows": {"H": [{**_evidence("red")[0], "met": False}]},
        EM_DISCHARGE_KEY: {"H": {"recorded_at": "2026-12-11T11:00:00Z", "evidence": "ran it"}},
    })
    assert met_em_legs(_PLAN, plan)["H"]["text"] == "ran it"


def test_a_failed_live_measure_never_closes_the_leg_and_a_passing_one_does(tmp_path):
    from coordinator_core.ops.dispatch_emit import live_measure_stage as lms

    (tmp_path / ".git").mkdir()
    (tmp_path / "docs/plans").mkdir(parents=True)
    plan = _setup(tmp_path / "docs/plans", None)
    assert lms._record("docs/plans/plan.md", "G", f"{lms.EVIDENCE_PREFIX} {lms.STATUS_NOT_MET} exit 1: red", tmp_path) is None
    assert met_em_legs(_PLAN, plan) == {}
    assert lms._record("docs/plans/plan.md", "G", f"{lms.EVIDENCE_PREFIX} {lms.STATUS_MET} ok", tmp_path) is None
    assert list(met_em_legs(_PLAN, plan)) == ["G"]
