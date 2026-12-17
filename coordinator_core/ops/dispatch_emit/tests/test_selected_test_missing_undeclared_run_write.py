"""A missing selected test no row declares is an undeclared run write; a zero-path code row selecting tests is refused at stage."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import ask_stage, ask_stage_plan
from coordinator_core.ops.dispatch_emit.ask_stage_blocks import AskStageError

RUN = "run-undeclared"
SELECTED = "scratch/warm-home-hmr-verification-f2f0b0/attempt-03/private-input-prep/test_prepare_pnpm.py"
KEPT = "tests/test_kept.py"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / KEPT).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (root / "state" / "warp" / RUN).mkdir(parents=True)
    (root / "state" / "warp" / RUN / "manifest.json").write_text(
        json.dumps({"declared_test_targets": [SELECTED]}), encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(tlr, "_pytest", lambda handed, cwd, remaining: (0, ["1 passed in 0.01s"]))
    return root


def _run(root: Path, declared_writes):
    tlr_writes = tlr._declared_writes
    tlr._declared_writes = lambda r, rid: list(declared_writes)
    try:
        return tlr.run([KEPT, SELECTED], base_sha=None, head_sha=None, base_export_out=None, budget_s=60.0,
                       cwd=str(root), run_id=RUN, removed=())
    finally:
        tlr._declared_writes = tlr_writes


def test_a_verdict_over_a_tree_lacking_the_selected_test_names_an_undeclared_run_write(repo):
    result = _run(repo, [])
    messages = [d["message"] for d in result["failing_detail"]]
    assert f"undeclared run write: {SELECTED}" in messages
    assert not any(m.startswith("selected-test-missing") for m in messages)
    assert result["status_after"] == "indeterminate"
    assert result["zero_run_cause"] == "overlay_incomplete"


def test_a_selected_test_a_row_declares_stays_selected_test_missing(repo):
    messages = [d["message"] for d in _run(repo, [SELECTED])["failing_detail"]]
    assert f"selected-test-missing: {SELECTED}" in messages
    assert not any(m.startswith("undeclared run write") for m in messages)


def _row(**extra):
    return {"id": "C0", "change_kind": "script-edit", "writes": [],
            "acceptance": f"python -m pytest {SELECTED} -q passes", **extra}


def test_a_zero_path_code_row_selecting_a_test_is_refused_naming_the_row():
    refusal = ask_stage_plan.zero_path_selected_test_refusal({"C0": _row()})
    assert refusal and "C0" in refusal and "declares zero paths" in refusal and SELECTED in refusal


def test_a_row_that_writes_the_selected_test_or_another_row_does_is_not_refused():
    assert ask_stage_plan.zero_path_selected_test_refusal({"C0": _row(writes=[SELECTED])}) is None
    other = {"id": "C1", "change_kind": "script-edit", "writes": [SELECTED]}
    assert ask_stage_plan.zero_path_selected_test_refusal({"C0": _row(), "C1": other}) is None


def test_a_verification_row_selecting_an_existing_tracked_test_or_a_row_with_no_selector_is_not_refused():
    tracked = "coordinator_core/ops/tests/test_test_leg_run_selected_test_missing.py"
    assert ask_stage_plan.zero_path_selected_test_refusal({
        "C0": _row(change_kind="verification", acceptance=f"python -m pytest {tracked} -q"),
    }) is None
    assert ask_stage_plan.zero_path_selected_test_refusal({"C0": _row(acceptance="docs read cleanly")}) is None


def test_stage_parser_names_the_unwritten_selector_after_a_written_one():
    row = _row(acceptance=f'python -m pytest "{KEPT}" "./{SELECTED}::test_prepare" -q')
    other = {"id": "C1", "change_kind": "script-edit", "writes": [KEPT]}
    refusal = ask_stage_plan.zero_path_selected_test_refusal({"C0": row, "C1": other})
    assert refusal and f"undeclared run write: {SELECTED}" in refusal


def test_production_stage_parse_refuses_before_any_spine_read(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    monkeypatch.setattr(ask_stage, "load_rows", lambda text: type("R", (), {"rows": [_row()]})())
    monkeypatch.setattr(ask_stage, "read_spine", lambda *a, **k: pytest.fail("stage proceeded to the spine"))
    with pytest.raises(AskStageError, match="C0 declares zero paths") as refused:
        ask_stage._parse_plan(tmp_path, plan, "x")
    assert f"undeclared run write: {SELECTED}" in str(refused.value)
