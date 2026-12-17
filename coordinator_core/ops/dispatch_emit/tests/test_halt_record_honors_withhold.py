"""A halt-record commit lands only the run's own artifacts: no pre-existing dirt, no withhold_paths path."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
from coordinator_core.ops.dispatch_emit import run_withhold, stage_dirt_snapshot
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_rel
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    RUN,
    _call,
    _git,
    _landed,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PLAN = "docs/plans/2026-12/p.md"
SIZING = "state/sizings/2026-12/s.yaml"


def _staged_run(root, *, snapshot: bool = True):
    """A plan tracked and edited before the run staged; the run's manifest declares it, its sizing is the run's own."""
    (root / "docs" / "plans" / "2026-12").mkdir(parents=True)
    (root / PLAN).write_text("seed\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed plan"], root)
    (root / PLAN).write_text("edited before the run started\n", encoding="utf-8")
    (root / SIZING).parent.mkdir(parents=True)
    (root / SIZING).write_text("run: sizing\n", encoding="utf-8")
    rec = _write_record(root, RUN)
    (rec / "run.json").write_text(json.dumps({"sizing_rel": SIZING}) + "\n", encoding="utf-8")
    head_blob = _git(["rev-parse", f"HEAD:{PLAN}"], root).strip()
    (rec / "manifest.json").write_text(
        json.dumps({"doc_writes": [PLAN], "write_baseline": {PLAN: head_blob}}), encoding="utf-8"
    )
    if snapshot:
        stage_dirt_snapshot.write_snapshot(root, rec)
    return rec


def _halt(root, **extra):
    return _call(root, {**LEDGER, "plan": PLAN}, **extra)


def _tree(root, out) -> set:
    return set(_landed(root, out, "--name-only")) if out.get("committed") else set()


def test_a_plan_dirty_before_the_run_and_untouched_stays_out_of_the_halt_commit(repo):
    _staged_run(repo)

    out = _halt(repo)

    assert out["committed"] is True, out
    names = _tree(repo, out)
    assert PLAN not in names
    assert SIZING in names and outcome_rel(RUN) in names
    assert out["withheld"][PLAN] == hrc.PRE_EXISTING_DIRT
    assert (repo / PLAN).read_text(encoding="utf-8") == "edited before the run started\n"
    assert PLAN in _git(["status", "--porcelain"], repo)


def test_the_same_plan_rewritten_by_the_run_still_lands(repo):
    _staged_run(repo)
    (repo / PLAN).write_text("the run rewrote this plan\n", encoding="utf-8")

    out = _halt(repo)

    assert out["committed"] is True, out
    assert PLAN in _tree(repo, out)
    assert PLAN not in (out.get("withheld") or {})


def test_a_path_named_by_withhold_paths_stays_out_and_dirty_while_the_run_artifacts_land(repo):
    rec = _staged_run(repo, snapshot=False)
    run_withhold.record(rec, [{"path": SIZING, "reason": "EM ruled this sizing out"}], "t")

    out = _halt(repo)

    assert out["committed"] is True, out
    names = _tree(repo, out)
    assert SIZING not in names
    assert outcome_rel(RUN) in names
    assert "EM ruled this sizing out" in out["withheld"][SIZING]
    assert SIZING in _git(["status", "--porcelain", "-uall"], repo)


def test_a_withheld_halt_plan_stays_dirty_and_is_not_committed(repo):
    rec = _staged_run(repo, snapshot=False)
    run_withhold.record(rec, [{"path": PLAN, "reason": "EM ruled this plan out"}], "t")
    (repo / PLAN).write_text("the run rewrote this plan\n", encoding="utf-8")

    out = _halt(repo)

    assert PLAN not in _tree(repo, out)
    assert "EM ruled this plan out" in (out.get("withheld") or {}).get(PLAN, "")
    assert PLAN in _git(["status", "--porcelain"], repo)


def test_no_withhold_and_no_pre_existing_dirt_lands_every_artifact(repo):
    _staged_run(repo, snapshot=False)
    (repo / PLAN).write_text("the run rewrote this plan\n", encoding="utf-8")

    out = _halt(repo)

    names = _tree(repo, out)
    assert {PLAN, SIZING, outcome_rel(RUN)} <= names
    assert not (out.get("withheld") or {})
    assert f"{RECORD_DIR_ROOT}/{RUN}" not in names
