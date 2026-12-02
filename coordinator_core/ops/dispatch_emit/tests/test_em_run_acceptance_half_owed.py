"""An executor row whose acceptance names an EM-run slot or command is owed[] like an em-performed row."""

from __future__ import annotations

from pathlib import Path

import yaml

from coordinator_core.ops.dispatch_emit.ask_stage import _handler
from coordinator_core.ops.dispatch_emit.em_only_act import em_run_acceptance_half, row_is_em_performed
from coordinator_core.ops.dispatch_emit.spine_read import em_discharge_eligible, read_spine
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply
from coordinator_core.ops.plan_tasks_mutate import EM_DISCHARGE_KEY, evidence_sidecar_path

RUN = "ask-20261202T000000-abc123"
PLAN_REL = "docs/plans/2026-12/2026-12-02-hairmatch.md"

_ACCEPT = "code lands. EM slot run: `pwsh scripts/run-slot.ps1 -Case hairmatch` reports PASS."

ROWS = f"""- id: C4
  title: hair match
  change_kind: code-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
  agent_type: coordinator:executor
  acceptance: "{_ACCEPT}"
  body: |
    Build it.
- id: C3
  title: consumer
  change_kind: code-edit
  surface: pkg/b.py
  writes:
    - pkg/b.py
  depends_on:
    - chunk: C4
      gate_kind: output-consumption-runtime
  body: |
    Consume it.
"""


def _plan(tmp_path: Path, rows: str = ROWS, discharge: dict | None = None) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n", encoding="utf-8", newline="\n"
    )
    if discharge:
        evidence_sidecar_path(plan).write_text(
            yaml.safe_dump({EM_DISCHARGE_KEY: discharge}), encoding="utf-8", newline="\n"
        )
    return plan


def _raw(**kw) -> dict:
    return {"id": "C4", "writes": ["pkg/a.py"], "agent_type": "coordinator:executor", **kw}


def test_helper_returns_the_act_for_an_executor_row_with_an_em_run_acceptance():
    raw = _raw(acceptance=_ACCEPT)
    assert em_run_acceptance_half(raw) == "pwsh scripts/run-slot.ps1 -Case hairmatch"
    assert row_is_em_performed(raw) is False


def test_helper_refuses_rows_with_no_em_run_half():
    assert em_run_acceptance_half(_raw(acceptance="python -m pytest tests/test_a.py is green")) is None
    assert em_run_acceptance_half(_raw()) is None
    assert em_run_acceptance_half({"id": "D1", "writes": ["docs/a.md"], "acceptance": _ACCEPT}) is None
    em_only = _raw(acceptance=_ACCEPT, blocked_on={"capability": "Workflow tool"})
    assert row_is_em_performed(em_only) is True
    assert em_run_acceptance_half(em_only) is None


def test_bare_slot_run_wording_without_a_command_is_not_an_em_run_clause():
    assert em_run_acceptance_half(_raw(acceptance="the slot run output is parsed by the helper.")) is None
    assert em_run_acceptance_half(_raw(acceptance="the slot leg is slow to boot.")) is None
    assert em_run_acceptance_half(_raw(acceptance="slot run: `pwsh a.ps1` passes.")) == "pwsh a.ps1"


def test_helper_reads_a_needs_slot_leg_command():
    raw = _raw(needs_slot=True, acceptance="`pwsh scripts/run-slot.ps1` passes")
    assert em_run_acceptance_half(raw) == "pwsh scripts/run-slot.ps1"
    assert em_run_acceptance_half({**raw, "needs_slot": False}) is None


def test_read_spine_owes_the_em_half_and_still_dispatches_the_code(tmp_path):
    exclusions: list = []
    rows = read_spine(_plan(tmp_path), exclusions=exclusions)
    assert [r.id for r in rows] == ["C4", "C3"]
    (entry,) = exclusions
    assert (entry["id"], entry["reason"]) == ("C4", "em-performed")
    assert entry["detail"] == (
        "EM: run pwsh scripts/run-slot.ps1 -Case hairmatch after the code lands; "
        "then plan.tasks.mutate em-discharge C4"
    )


def test_discharge_without_a_commit_does_not_close_the_executor_row(tmp_path):
    raw = _raw(acceptance=_ACCEPT)
    assert em_discharge_eligible(raw, entry={"evidence": "slot ran"}) is False
    assert em_discharge_eligible(raw, entry={"evidence": "slot ran", "commit": "3da451b"}) is True
    exclusions: list = []
    read_spine(
        _plan(tmp_path, discharge={"C4": {"recorded_at": "2026-12-02T01:00:00Z", "evidence": "slot ran"}}),
        exclusions=exclusions,
    )
    assert [(e["id"], e["reason"]) for e in exclusions] == [("C4", "em-performed")]


def test_discharge_with_commit_and_evidence_releases_the_row(tmp_path):
    entry = {"recorded_at": "2026-12-02T01:00:00Z", "evidence": "slot ran", "commit": "3da451b"}
    exclusions: list = []
    rows = read_spine(_plan(tmp_path, discharge={"C4": entry}), exclusions=exclusions)
    assert [r.id for r in rows] == ["C3"]
    assert [(e["id"], e["reason"]) for e in exclusions] == [("C4", "em-discharged")]


def test_stage_lists_the_em_half_in_owed_and_keeps_the_row_staged(tmp_path):
    plan = _plan(tmp_path)
    reply = read_stage_reply(tmp_path, _handler({"run_id": RUN, "plan_path": PLAN_REL}, repo_root=tmp_path))
    assert plan.exists()
    owed = {o["id"]: o for o in reply["owed"]}
    assert owed["C4"]["reason"] == "em-performed"
    assert "em-discharge C4" in owed["C4"]["detail"]
    staged = {r["id"] for r in reply["rows"]}
    assert {"C4", "C3"} <= staged
