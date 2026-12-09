"""emit_script dispatches click-through rows as a walk wave: walk-only plans emit, mixed plans walk last, hosted rows BLOCK."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.emit import NoWavesError, emit_script
from coordinator_core.ops.dispatch_emit.spine_read import EM_OWNED_REASONS, read_spine

from .conftest import REVIEW_KW

_WALK = (
    "- id: CLICK1\n  title: click the standings tab\n  change_kind: verification\n"
    "  surface: apps/web\n  performer: em\n  queue_scope: project\n  disposition: open\n"
    "  body: |\n    Open the app, click the standings tab, see the table.\n"
)
_HOSTED = (
    "- id: CLICK2\n  title: pay with the live vendor\n  change_kind: verification\n"
    "  surface: apps/web\n  performer: em\n  hosted: true\n  queue_scope: project\n  disposition: open\n"
    "  body: |\n    Pay through the real vendor.\n"
)
_CODE = (
    "- id: C1\n  title: code\n  change_kind: doc-edit\n  surface: docs/x/c1.md\n"
    "  writes:\n    - docs/x/c1.md\n  queue_scope: project\n  disposition: open\n"
    "  disjoint_parallel: true\n  body: |\n    Do C1.\n"
)


def _plan(tmp_path: Path, rows: str) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    path = tmp_path / "docs/plans/p.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '---\ntitle: "p"\nsizing_object: null\n---\n\n# p\n\n## Goal\n\ng\n\n'
        f"## Tasks\n\n```yaml plan-tasks\n{rows}```\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _emit(tmp_path: Path, rows: str) -> str:
    return emit_script(_plan(tmp_path, rows), repo_root=tmp_path, **REVIEW_KW)


def test_walk_only_plan_emits_a_walk_leg_not_zero_waves(tmp_path: Path) -> None:
    script = _emit(tmp_path, _WALK)
    assert "label: 'walk-leg:CLICK1'" in script
    assert "coordinator/bin/walk-leg.py run" in script
    assert "agentType: 'coordinator:executor'" in script


def test_emitted_scripts_pass_the_workflow_contract(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.emit import assert_zero_errors

    walk_only = tmp_path / "walk_only"
    mixed = tmp_path / "mixed"
    walk_only.mkdir()
    mixed.mkdir()
    assert_zero_errors(_emit(walk_only, _WALK))
    assert_zero_errors(_emit(mixed, _CODE + _WALK))


def test_walk_row_is_not_an_owed_run_leg(tmp_path: Path) -> None:
    script = _emit(tmp_path, _WALK)
    assert "owed-run" not in script
    exclusions: list = []
    read_spine(_plan(tmp_path, _WALK), exclusions=exclusions, walk_rows=[])
    assert {e["id"]: e["reason"] for e in exclusions} == {"CLICK1": "walk"}
    assert "walk" not in EM_OWNED_REASONS


def test_a_caller_not_asking_for_walks_still_sees_the_row_em_performed(tmp_path: Path) -> None:
    exclusions: list = []
    read_spine(_plan(tmp_path, _WALK), exclusions=exclusions)
    assert {e["id"]: e["reason"] for e in exclusions} == {"CLICK1": "em-performed"}


def test_mixed_plan_walks_after_its_code_rows(tmp_path: Path) -> None:
    script = _emit(tmp_path, _CODE + _WALK)
    walk_at = script.index("label: 'walk-leg:CLICK1'")
    assert script.index("'C1'") < walk_at
    assert script.index("_commitChain;") < walk_at
    assert script.count("label: 'walk-leg:CLICK1'") == 1
    wave_head = script.index("  if (!_halted) {\n  phase('Walk');")
    assert wave_head < walk_at


def test_hosted_row_reports_blocked_and_dispatches_no_walk_leg(tmp_path: Path) -> None:
    script = _emit(tmp_path, _HOSTED)
    assert "walk-leg:" not in script.replace("walk-leg.py", "")
    assert "Walk row CLICK2 BLOCKED" in script
    exclusions: list = []
    read_spine(_plan(tmp_path, _HOSTED), exclusions=exclusions, walk_rows=[])
    (entry,) = exclusions
    assert entry["reason"] == "walk-blocked-hosted"
    assert entry["reason"] in EM_OWNED_REASONS


def test_hosted_beside_a_walkable_row_gets_one_walk_leg_and_one_blocked(tmp_path: Path) -> None:
    script = _emit(tmp_path, _WALK + _HOSTED)
    assert "label: 'walk-leg:CLICK1'" in script
    assert "label: 'walk-leg:CLICK2'" not in script
    assert "Walk row CLICK2 BLOCKED" in script


def test_a_plan_with_no_open_rows_still_refuses_zero_waves(tmp_path: Path) -> None:
    closed = _CODE.replace("disposition: open", "disposition: coded")
    with pytest.raises(NoWavesError):
        _emit(tmp_path, closed)
