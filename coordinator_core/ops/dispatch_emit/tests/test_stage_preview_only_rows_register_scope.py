"""A scoped (`only_rows`) stage leaves register rows owned by a non-selected plan row out of the claim check."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

PLAN_REL = "docs/plans/2026-10-24-scoped.md"
SIZING_REL = "state/sizings/2026-10-24-scoped.yaml"

SIZING = """schema: sizing-object
name: scoped
estimate:
  tshirt: M
route: plan
requirement_register:
  rows:
  - id: R1
    source_text: first
    anchor: relayed
    surface: internal
    status: open
    claimed_by: []
  - id: R2
    source_text: second
    anchor: relayed
    surface: internal
    status: open
    claimed_by: []
"""


def _plan(b_registers: str) -> str:
    return (
        f"---\ntitle: fixture\nsizing_object: {SIZING_REL}\nregister_claims:\n"
        f"  sizing: {SIZING_REL}\n  rows: [R1]\n---\n# Fixture\n\n## Tasks\n\n"
        "```yaml plan-tasks\n"
        "- id: A1\n  title: selected row\n  change_kind: code-edit\n  surface: pkg/a.py\n"
        "  writes:\n    - pkg/a.py\n  register_rows: [R1]\n"
        "- id: B1\n  title: sibling row\n  change_kind: code-edit\n  surface: pkg/b.py\n"
        f"  writes:\n    - pkg/b.py\n  register_rows: {b_registers}\n"
        "```\n"
    )


def _repo(tmp_path: Path, b_registers: str) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / PLAN_REL).write_text(_plan(b_registers), encoding="utf-8", newline="\n")
    (tmp_path / SIZING_REL).write_text(SIZING, encoding="utf-8", newline="\n")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_scoped_stage_excludes_rows_owned_by_a_non_selected_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path, "[R2]")
    monkeypatch.setattr(ask_stage, "_claim_register_rows", lambda *a, **k: pytest.fail("a scoped stage must not claim"))
    plan_before = _sha(tmp_path / PLAN_REL)
    manifest = ask_stage.stage(tmp_path, run_id="r1", plan_rel=PLAN_REL, only_rows=["A1"])
    assert manifest is not None
    assert _sha(tmp_path / PLAN_REL) == plan_before
    assert list((tmp_path / RECORD_DIR_ROOT).rglob("manifest.json"))


def test_scoped_stage_still_refuses_a_row_no_plan_row_owns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path, "[]")
    monkeypatch.setattr(ask_stage, "_claim_register_rows", lambda *a, **k: None)
    with pytest.raises(ask_stage.AskStageError) as exc:
        ask_stage.stage(tmp_path, run_id="r1", plan_rel=PLAN_REL, only_rows=["A1"])
    assert str(exc.value).startswith("REGISTER-ROWS-UNCLAIMED") and "R2" in str(exc.value)
    assert not list((tmp_path / RECORD_DIR_ROOT).rglob("manifest.json"))


def test_unscoped_stage_keeps_the_refusal_for_a_row_owned_only_by_a_sibling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path, "[R2]")
    monkeypatch.setattr(ask_stage, "_claim_register_rows", lambda *a, **k: None)
    with pytest.raises(ask_stage.AskStageError) as exc:
        ask_stage.stage(tmp_path, run_id="r1", plan_rel=PLAN_REL)
    assert str(exc.value).startswith("REGISTER-ROWS-UNCLAIMED") and "R2" in str(exc.value)
