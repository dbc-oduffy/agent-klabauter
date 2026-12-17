"""`exact_rows=True` stages exactly the selected ids under a resume snapshot, refusing instead of widening."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage, resume_snapshot
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_stage import AskStageError, stage
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_resume_added_rows import PLAN_REL, RUN, _dep, _plan, _row

EXTRA = [f"X{n}" for n in range(14)]
SIZING = {"requirement_register": {"rows": [{"id": "R1", "status": "open"}]}}


@pytest.fixture(autouse=True)
def _sizing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_stage, "_run_sizing", lambda root, rel: SIZING)


def _staged_ids(tmp_path: Path) -> set[str]:
    manifest = json.loads((record_dir(tmp_path, RUN) / "manifest.json").read_text(encoding="utf-8"))
    return {r["id"] for r in manifest["rows"]}


def _fifa_shape(tmp_path: Path) -> None:
    _plan(tmp_path, _row("C0") + _row("C1") + _row("C6") + "".join(_row(x) for x in EXTRA))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["C0"], ["C1", "C6", *EXTRA], reasons={"C0": "landed"})


def test_ledger_resume_with_snapshot_widens_without_exact_rows(tmp_path: Path) -> None:
    _fifa_shape(tmp_path)
    stage(tmp_path, run_id=RUN, plan_rel=PLAN_REL, only_rows=["C1", "C6"], ledger_resume=True)
    assert _staged_ids(tmp_path) == {"C1", "C6", *EXTRA}


def test_exact_rows_stages_only_the_selection_under_a_snapshot(tmp_path: Path) -> None:
    _fifa_shape(tmp_path)
    stage(tmp_path, run_id=RUN, plan_rel=PLAN_REL, only_rows=["C1", "C6"], ledger_resume=True, exact_rows=True)
    assert _staged_ids(tmp_path) == {"C1", "C6"}


def test_exact_rows_refuses_an_open_dependency_outside_the_selection(tmp_path: Path) -> None:
    _plan(tmp_path, _row("C1", _dep("C2")) + _row("C2"))
    with pytest.raises(AskStageError, match="C2"):
        stage(tmp_path, run_id=RUN, plan_rel=PLAN_REL, only_rows=["C1"], ledger_resume=True, exact_rows=True)


def test_default_still_pulls_the_open_dependency_in(tmp_path: Path) -> None:
    _plan(tmp_path, _row("C1", _dep("C2")) + _row("C2"))
    stage(tmp_path, run_id=RUN, plan_rel=PLAN_REL, only_rows=["C1"], ledger_resume=True)
    assert _staged_ids(tmp_path) == {"C1", "C2"}


def test_exact_rows_accepts_a_dependency_inside_the_selection(tmp_path: Path) -> None:
    _plan(tmp_path, _row("C1", _dep("C2")) + _row("C2") + _row("C3"))
    stage(tmp_path, run_id=RUN, plan_rel=PLAN_REL, only_rows=["C1", "C2"], ledger_resume=True, exact_rows=True)
    assert _staged_ids(tmp_path) == {"C1", "C2"}
