"""assemble_from_share keeps the judge's per-row verdicts in the criterion block."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.review_mint import share_stages
from coordinator_core.ops.review_mint.share_stages import assemble_from_share
from coordinator_core.ops.review_mint.tests.test_share_stages_test_verdict import PLAN, _sc, _share

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ROWS = [{"id": "R1", "claim": "this-plan", "status": "met", "wired": True, "observed_ref": "x"}]


@pytest.fixture(autouse=True)
def _rostered_delivery_verifier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(share_stages, "_delivery_verifier_rostered", lambda _root: True)
    monkeypatch.setattr(share_stages, "_head_commit_time", lambda _root, _head: 0)


def _criterion(root: Path, judge_result=None) -> dict:
    return assemble_from_share(
        repo_root=root, session_id="sess-1", plan_id=PLAN, plan_stem=None,
        head="HEAD", judge_result=judge_result,
    )["stage_returns"]["criterion"]


def test_a_passed_judge_result_keeps_its_register_rows(tmp_path: Path) -> None:
    _share(tmp_path, status="pass")
    got = _criterion(tmp_path, {"status": "met", "observation": "holds", "register_rows": ROWS})
    assert got["register_rows"] == ROWS


def test_a_judge_sidecar_keeps_its_register_rows(tmp_path: Path) -> None:
    _share(tmp_path, status="pass")
    _sc(tmp_path / ".coordinator-local" / "subagent-share" / "sess-1", "coordinator-exit-criterion-judge.j1.md",
        agent_type="coordinator:exit-criterion-judge", target_plan=PLAN, status="met",
        observation="holds", register_rows=ROWS)
    assert _criterion(tmp_path)["register_rows"] == ROWS


_CARRIED = {"coverage": {"verdict": "COVERED"}, "judged_files": ["a.py"], "judge_status": "met"}


def test_the_judges_coverage_files_and_status_are_carried(tmp_path: Path) -> None:
    _share(tmp_path, status="pass")
    got = _criterion(tmp_path, {"status": "met", "observation": "holds", **_CARRIED})
    assert {k: got[k] for k in _CARRIED} == _CARRIED


def test_a_judge_sidecar_carries_them_too(tmp_path: Path) -> None:
    _share(tmp_path, status="pass")
    _sc(tmp_path / ".coordinator-local" / "subagent-share" / "sess-1", "coordinator-exit-criterion-judge.j1.md",
        agent_type="coordinator:exit-criterion-judge", target_plan=PLAN, status="met",
        observation="holds", **_CARRIED)
    got = _criterion(tmp_path)
    assert {k: got[k] for k in _CARRIED} == _CARRIED


def test_a_verdict_with_no_rows_adds_no_key(tmp_path: Path) -> None:
    _share(tmp_path, status="pass")
    assert "register_rows" not in _criterion(tmp_path, {"status": "met", "observation": "holds"})
