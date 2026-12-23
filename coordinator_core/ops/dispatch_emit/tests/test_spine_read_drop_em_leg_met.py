"""drop_em_leg_met removes exactly the rows read_spine reasons em-leg-met."""

from __future__ import annotations

from pathlib import Path

import yaml

from coordinator_core.ops.dispatch_emit.spine_read import drop_em_leg_met, read_spine
from coordinator_core.ops.plan_tasks_mutate import evidence_sidecar_path
from coordinator_core.ops.plan_tasks_render import load_rows

_CMD = "pwsh -NoProfile -File scripts/build-plugin.ps1 -EngineVersion 5.8"
_G = (
    "- id: G\n  title: build\n  change_kind: verification\n  surface: scripts/build-plugin.ps1\n"
    f"  writes: []\n  agent_type: coordinator:executor\n  body: |\n    Run `{_CMD}`.\n"
)
_GATED = _G + "  external_gate:\n    - name: pm-ok\n      blocks: execution\n"
_C17 = (
    "- id: C17\n  title: next\n  change_kind: doc-edit\n  surface: docs/x/c17.md\n"
    "  writes:\n    - docs/x/c17.md\n"
)
_EVIDENCE = [{"recorded_at": "2026-12-11T10:00:00Z", "text": "22/22 pass"}]


def _plan(tmp_path: Path, g: str = _G, evidence: list | None = None) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    plan = tmp_path / "docs/plans/p.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{g}{_C17}```\n",
        encoding="utf-8",
        newline="\n",
    )
    if evidence is not None:
        evidence_sidecar_path(plan).write_text(
            yaml.safe_dump({"rows": {"G": evidence}}), encoding="utf-8", newline="\n"
        )
    return plan


def _drop(plan: Path) -> list:
    text = plan.read_text(encoding="utf-8")
    return drop_em_leg_met(plan, text, load_rows(text).rows, ["G", "C17"])


def test_met_em_leg_is_dropped_and_matches_read_spine_reason(tmp_path):
    plan = _plan(tmp_path, evidence=_EVIDENCE)
    assert _drop(plan) == ["C17"]
    held: list = []
    read_spine(plan, exclusions=held)
    assert {e["id"]: e["reason"] for e in held}["G"] == "em-leg-met"


def test_em_leg_without_evidence_is_kept(tmp_path):
    assert _drop(_plan(tmp_path)) == ["G", "C17"]


def test_uncleared_execution_gate_keeps_the_met_row(tmp_path):
    plan = _plan(tmp_path, g=_GATED, evidence=_EVIDENCE)
    assert _drop(plan) == ["G", "C17"]
    held: list = []
    read_spine(plan, exclusions=held)
    assert {e["id"]: e["reason"] for e in held}["G"] == "external_gate"


def test_dispatchable_row_with_evidence_is_kept(tmp_path):
    plan = _plan(tmp_path, evidence=_EVIDENCE)
    text = plan.read_text(encoding="utf-8")
    assert drop_em_leg_met(plan, text, load_rows(text).rows, ["C17"]) == ["C17"]


def test_correcting_a_red_entry_reopens_the_row_and_keeps_the_original(tmp_path):
    """A red result recorded as plain evidence closed the row; appending a not-met entry reopens it."""
    from coordinator_core.ops.plan_tasks_mutate import _evidence_append, read_row_evidence

    plan = _plan(tmp_path, evidence=[{"recorded_at": "2026-12-11T10:00:00Z", "text": "Measured red"}])
    assert _drop(plan) == ["C17"]

    reply = _evidence_append("docs/plans/p.md", "G", "the entry above is a red run", tmp_path, tmp_path / ".git", met=False)

    assert reply["applied"] is True
    assert _drop(plan) == ["G", "C17"]
    assert [e["text"] for e in read_row_evidence(plan, "G")] == ["Measured red", "the entry above is a red run"]
    held: list = []
    read_spine(plan, exclusions=held)
    assert {e["id"]: e["reason"] for e in held}["G"] == "em-performed"


def test_an_unmarked_entry_leaves_an_em_leg_open_and_met_true_closes_it(tmp_path):
    from coordinator_core.ops.plan_tasks_mutate import _evidence_append

    plan = _plan(tmp_path)
    args = ("docs/plans/p.md", "G", "ran it", tmp_path, tmp_path / ".git")
    message = _evidence_append(*args)["message"]
    assert "stays open" in message and "met: true" in message
    assert _drop(plan) == ["G", "C17"]
    assert "counts as met" in _evidence_append(*args, met=True)["message"]
    assert _drop(plan) == ["C17"]
    assert "stays open" in _evidence_append(*args, met=False)["message"]
    assert _drop(plan) == ["G", "C17"]
    assert "error" in _evidence_append(*args, met="no")
