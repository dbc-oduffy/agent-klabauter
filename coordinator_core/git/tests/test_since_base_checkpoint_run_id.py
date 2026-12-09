"""since_base_overlap: an explicit Checkpoint-Run-Id decides a checkpoint's ownership before plan/base."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.git import since_base_overlap
from coordinator_core.git.tests.test_since_base_overlap import PATH, PLAN, _base_lines, _join, _Repo
from coordinator_core.ops.dispatch_emit.landing_integrity import SINCE_BASE_OVERLAP

RUN = "warp-2026-12-09-x-579f8b-20261209T001510-00b866"
OTHER = "warp-2026-12-09-x-579f8b-20261209T020000-111111"
BASE = "b" * 40


def _msg(run_id=None, plan=PLAN, base=BASE[:12]) -> str:
    lines = ["checkpoint(C1): t", "", f"Checkpoint-Plan: {plan}", f"Checkpoint-Base: {base}"]
    if run_id:
        lines.append(f"Checkpoint-Run-Id: {run_id}")
    return "\n".join(lines)


def test_same_run_id_is_own():
    assert since_base_overlap.is_own_commit(_msg(RUN), PLAN, BASE, run_id=RUN)


def test_different_run_id_with_identical_plan_and_base_is_foreign():
    assert not since_base_overlap.is_own_commit(_msg(OTHER), PLAN, BASE, run_id=RUN)


def test_same_run_id_is_own_even_when_plan_and_base_differ():
    assert since_base_overlap.is_own_commit(_msg(RUN, plan="docs/plans/other.md", base="c" * 12), PLAN, BASE, run_id=RUN)


def test_genuinely_foreign_commit_is_foreign():
    assert not since_base_overlap.is_own_commit("peer commit", PLAN, BASE, run_id=RUN)
    assert not since_base_overlap.is_own_commit(_msg(plan="docs/plans/other.md"), PLAN, BASE, run_id=RUN)


def test_unstamped_legacy_commit_keeps_plan_base_classification():
    assert since_base_overlap.is_own_commit(_msg(), PLAN, BASE, run_id=RUN)
    assert since_base_overlap.is_own_commit(_msg(), PLAN, BASE)
    assert since_base_overlap.is_own_commit(_msg(OTHER), PLAN, BASE)


def _scenario(tmp_path: Path, run_trailer: str) -> str:
    repo = _Repo(tmp_path)
    base_lines = _base_lines()
    base = repo.commit({PATH: _join(base_lines)}, "base")
    repo.commit({PATH: _join(base_lines + ["checkpoint_line = 1\n"])}, _msg(run_trailer, base=base[:12]))
    repo.land(_join(base_lines))
    return base


def test_own_checkpoint_is_not_an_overlap(tmp_path: Path) -> None:
    base = _scenario(tmp_path, RUN)
    assert since_base_overlap.find_overlaps(tmp_path, [PATH], base, run_id=RUN, plan=PLAN) == []


def test_same_plan_different_run_checkpoint_is_still_an_overlap(tmp_path: Path) -> None:
    base = _scenario(tmp_path, OTHER)
    findings = since_base_overlap.find_overlaps(tmp_path, [PATH], base, run_id=RUN, plan=PLAN)
    assert [(f.path, f.reason) for f in findings] == [(PATH, SINCE_BASE_OVERLAP)]
