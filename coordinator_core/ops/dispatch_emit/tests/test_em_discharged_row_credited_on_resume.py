"""A recorded em-discharge credits an executor row on a ledger resume: the row is not re-staged and its dependent is."""

from __future__ import annotations

from pathlib import Path

import yaml

from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.plan_tasks_mutate import EM_DISCHARGE_KEY, evidence_sidecar_path

PLAN_REL = "docs/plans/p.md"
SPINE = (
    "- id: C3\n  title: floors\n  change_kind: script-edit\n  surface: src/c3.py\n  writes:\n    - src/c3.py\n"
    "  register_rows: [R2]\n  agent_type: coordinator:executor\n  disposition: open\n"
    "- id: C4\n  title: dependent\n  change_kind: script-edit\n  surface: src/c4.py\n  writes:\n    - src/c4.py\n"
    "  register_rows: [R2]\n  agent_type: coordinator:executor\n  disposition: open\n"
    "  depends_on:\n    - chunk: C3\n      gate_kind: output-consumption-runtime\n"
)
RESUME = {"blocking": ["R2"], "ledger_item_ids": ["R2"], "rulable_ids": ["R2"], "unlanded": ["C4"]}
VERIFIED = {"recorded_at": "2026-12-16T00:26:16Z", "text": "pre-existing red", "writes_verified": True, "evidence": "red at HEAD"}
UNCITED = {"recorded_at": "2026-12-16T00:26:16Z", "text": "ran"}


def _repo(tmp_path: Path, entry: dict | None) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(f"---\ntitle: p\n---\n\n## Tasks\n\n```yaml plan-tasks\n{SPINE}```\n", encoding="utf-8", newline="\n")
    if entry is not None:
        evidence_sidecar_path(plan).write_text(
            yaml.safe_dump({EM_DISCHARGE_KEY: {"C3": entry}}), encoding="utf-8", newline="\n"
        )
    return tmp_path


def test_discharged_row_is_not_restaged_and_its_dependent_is(tmp_path):
    repo = _repo(tmp_path, VERIFIED)
    assert ask_gate._spine_resume_rows(repo, PLAN_REL, ["R2: blocking"], dict(RESUME)) == ["C4"]


def test_discharged_row_is_not_restaged_when_no_owing_row_is_listed_unlanded(tmp_path):
    repo = _repo(tmp_path, VERIFIED)
    assert ask_gate._spine_resume_rows(repo, PLAN_REL, ["R2"], {**RESUME, "unlanded": []}) == ["C4"]


def test_uncited_discharge_still_restages_the_row(tmp_path):
    repo = _repo(tmp_path, UNCITED)
    assert ask_gate._spine_resume_rows(repo, PLAN_REL, ["R2"], {**RESUME, "unlanded": []}) == ["C3", "C4"]


def test_no_discharge_still_restages_the_row(tmp_path):
    repo = _repo(tmp_path, None)
    assert ask_gate._spine_resume_rows(repo, PLAN_REL, ["R2"], {**RESUME, "unlanded": []}) == ["C3", "C4"]
