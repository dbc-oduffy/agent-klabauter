"""read_spine counts an EM leg with appended evidence as satisfied so its dependents are dispatchable."""

from __future__ import annotations

from pathlib import Path

import yaml

from coordinator_core.ops.dispatch_emit.spine_read import read_spine
from coordinator_core.ops.plan_tasks_mutate import evidence_sidecar_path

_CMD = "pwsh -NoProfile -File scripts/build-plugin.ps1 -EngineVersion 5.8"
_G = (
    "- id: G\n  title: build\n  change_kind: verification\n  surface: scripts/build-plugin.ps1\n"
    f"  writes: []\n  agent_type: coordinator:executor\n  body: |\n    Run `{_CMD}`.\n"
)
_C17 = (
    "- id: C17\n  title: next\n  change_kind: doc-edit\n  surface: docs/x/c17.md\n"
    "  writes:\n    - docs/x/c17.md\n"
    "  depends_on:\n    - chunk: G\n      gate_kind: output-consumption-runtime\n"
)


def _plan(tmp_path: Path, evidence: list | None = None) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    plan = tmp_path / "docs/plans/p.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{_G}{_C17}```\n",
        encoding="utf-8",
        newline="\n",
    )
    if evidence is not None:
        evidence_sidecar_path(plan).write_text(
            yaml.safe_dump({"rows": {"G": evidence}}), encoding="utf-8", newline="\n"
        )
    return plan


def test_em_leg_with_evidence_is_satisfied_and_dependent_dispatchable(tmp_path):
    held: list = []
    plan = _plan(tmp_path, [{"recorded_at": "2026-12-11T10:00:00Z", "text": "22/22 pass"}])
    rows = read_spine(plan, exclusions=held)
    assert [r.id for r in rows] == ["C17"]
    by_id = {e["id"]: e for e in held}
    assert by_id["G"]["reason"] == "em-leg-met"
    assert "2026-12-11T10:00:00Z" in by_id["G"]["detail"]
    assert "C17" not in by_id


def test_em_leg_without_evidence_keeps_its_hold(tmp_path):
    held: list = []
    rows = read_spine(_plan(tmp_path), exclusions=held)
    assert rows == []
    by_id = {e["id"]: e for e in held}
    assert by_id["G"]["reason"] == "em-performed"
    assert "C17" in by_id
