"""The op-local spine writers (mechanical repairs, capture persist, seam fix) dump through spine_dump and refuse an unparseable spine."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import coordinator_core.ops.plan_apply_mechanical_repairs as repairs_mod
import coordinator_core.ops.plan_tasks_mutate as ptm
from coordinator_core.ops import spine_dump
from coordinator_core.ops.plan_capture_persist import PersistError, dump_rows, splice_tasks
from coordinator_core.ops.plan_seam_fix import _write_edges
from coordinator_core.ops.spine_dump import SpineWriteRefused
from coordinator_core.ops.tests.test_plan_apply_mechanical_repairs import (
    _CLAIMS_R1,
    _PLAN_REL,
    _plan,
    _run,
    _seed,
    repo,  # noqa: F401 -- fixture
)
from coordinator_core.ops.tests.test_roadmap_baton_backfill import repo as backfill_repo  # noqa: F401 -- fixture
from coordinator_core.ops.tests.test_plan_tasks_mutate import (
    _PLAN_THREE_ROWS,
    _make_git_repo,
    _seed_plan,
)

CLAIM = "owed by this plan: the C6 memo #x"
EDGE = {
    "plan": "docs/plans/other.md",
    "chunk": "C1",
    "gate_kind": "output-consumption-runtime",
    "note": "orders the shared write: a #b",
}
FALSIFIER = {"kind": "uncheckable-to-falsifier-row", "target": "A1", "instruction": CLAIM}


def _fence(text: str) -> list:
    return yaml.safe_load(text.split("```yaml plan-tasks\n")[1].split("```")[0])


def test_falsifier_with_colon_and_hash_claim_round_trips(repo) -> None:  # noqa: F811
    plan = _seed(repo, _plan(_CLAIMS_R1))

    out = _run(repo, [FALSIFIER])

    assert len(out["applied"]) == 1, out
    rows = _fence(plan.read_text(encoding="utf-8"))
    assert [r["id"] for r in rows] == ["C1", "F1"]
    assert CLAIM in rows[1]["acceptance"]


def test_falsifier_refuses_an_invalid_dump_and_leaves_the_plan_unchanged(repo, monkeypatch) -> None:  # noqa: F811
    plan = _seed(repo, _plan(_CLAIMS_R1))
    before = plan.read_bytes()
    monkeypatch.setattr(repairs_mod, "dump_spine_rows", lambda rows: "- id: F1\n  acceptance: owed by this plan: x\n")

    out = _run(repo, [FALSIFIER])

    assert out["exit_code"] != 0, out
    assert "spine write refused" in str(out)
    assert plan.read_bytes() == before


def test_capture_persist_dump_is_the_spine_dumper_and_round_trips() -> None:
    rows = [{"id": "C1", "title": "a: b #c", "body": "line one: x\nline two #y\n"}]
    assert dump_rows(rows) == spine_dump.dump_spine_rows(rows)
    scaffold = "## Tasks\n\n```yaml plan-tasks\n- id: C0\n  title: sample\n```\n"

    out = splice_tasks(scaffold, rows)

    assert _fence(out) == rows


def test_capture_persist_refuses_an_invalid_dump(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.ops.plan_capture_persist as capture

    monkeypatch.setattr(capture, "dump_rows", lambda rows: "- id: C1\n  acceptance: a: b\n")
    scaffold = "## Tasks\n\n```yaml plan-tasks\n- id: C0\n  title: sample\n```\n"

    with pytest.raises(PersistError, match="spine write refused"):
        capture.splice_tasks(scaffold, [{"id": "C1"}])


def test_seam_fix_writes_an_edge_through_the_gate(tmp_path: Path) -> None:
    repo_root = _make_git_repo(tmp_path)
    plan = _seed_plan(repo_root, "seam.md", _PLAN_THREE_ROWS)

    assert _write_edges(repo_root, "docs/plans/seam.md", [{"row": "C3", "edge": EDGE}])

    row = next(r for r in _fence(plan.read_text(encoding="utf-8")) if r["id"] == "C3")
    assert row["depends_on_plan"] == [EDGE]


def test_seam_fix_refuses_an_invalid_patched_body_and_leaves_the_plan_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = _make_git_repo(tmp_path)
    plan = _seed_plan(repo_root, "seam-bad.md", _PLAN_THREE_ROWS)
    before = plan.read_bytes()
    monkeypatch.setattr(ptm, "_patch_body", lambda body, original, rows: "- id: C3\n  acceptance: owed by this plan: x\n")

    with pytest.raises(SpineWriteRefused):
        _write_edges(repo_root, "docs/plans/seam-bad.md", [{"row": "C3", "edge": EDGE}])

    assert plan.read_bytes() == before


def _backfill_refusing_credit(monkeypatch: pytest.MonkeyPatch, fail_on_call: int):
    from coordinator_core.roadmap import baton_backfill

    real, calls = baton_backfill._credit, []

    def credit(text, rows):
        calls.append(1)
        if len(calls) == fail_on_call:
            raise SpineWriteRefused("unparseable spine")
        return real(text, rows)

    monkeypatch.setattr(baton_backfill, "_credit", credit)


def test_baton_backfill_dry_run_reports_a_refused_credit_and_writes_nothing(
    backfill_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.tests import test_roadmap_baton_backfill as tb

    tb._setup_partial(backfill_repo)
    before = tb._snapshot(backfill_repo)
    _backfill_refusing_credit(monkeypatch, fail_on_call=1)

    out = tb._call(backfill_repo, met_by={tb.PLAN: {"C1": backfill_repo.second}})

    assert "stamped spine refused" in out["refused"][tb.PLAN]
    assert out["proposals"] == [] and out["stamped"] == []
    assert tb._snapshot(backfill_repo) == before


def test_baton_backfill_apply_refuses_a_refused_credit_and_writes_nothing(
    backfill_repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.tests import test_roadmap_baton_backfill as tb

    tb._setup_partial(backfill_repo)
    before = tb._snapshot(backfill_repo)
    _backfill_refusing_credit(monkeypatch, fail_on_call=2)

    out = tb._call(backfill_repo, dry_run=False, met_by={tb.PLAN: {"C1": backfill_repo.second}})

    assert "stamped spine refused" in out["refused"][tb.PLAN] and "nothing written" in out["refused"][tb.PLAN]
    assert out["stamped"] == []
    assert tb._snapshot(backfill_repo) == before
