"""`unmarked_run`: finding a staged run with no halt marker, and settling it before a refire mints or resumes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, run_token, unmarked_run
from coordinator_core.ops.dispatch_emit.ask_gate import _mark_token_spent
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-12-01-unmarked.yaml"
OTHER = "state/sizings/2026-12-01-elsewhere.yaml"
OLD = "warp-2026-12-01-unmarked-20261201T010101-aaaaaa"
NEW = "warp-2026-12-01-unmarked-20261201T020202-bbbbbb"


from coordinator_core.ops.dispatch_emit.tests.test_refire_two_halted_runs_one_sizing import repo  # noqa: F401,E402


@pytest.fixture
def root(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git" / "objects").mkdir(parents=True)
    (repo / ".git" / "refs").mkdir()
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return repo


def _stage(root: Path, run_id: str, stage: str = "staged", sizing: str = SIZING, owner: str = "") -> Path:
    rd = root / RECORD_DIR_ROOT / run_id
    rd.mkdir(parents=True, exist_ok=True)
    body = {"stage": stage, **({"session_id": owner} if owner else {})}
    (rd / "run-stage.json").write_text(json.dumps(body), encoding="utf-8")
    (rd / "run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8")
    return rd


def _spent(root: Path, run_id: str) -> Path:
    rd = _stage(root, run_id)
    _mark_token_spent(root, run_id)
    return rd


def _unspent(root: Path, run_id: str) -> Path:
    rd = _stage(root, run_id)
    run_token.mint(root, run_id, f"scratch/warp/{run_id}.workflow.mjs", sizing_rel=SIZING)
    return rd


def test_find_names_a_spent_run_and_an_unspent_run_apart(root: Path) -> None:
    _spent(root, OLD)
    assert unmarked_run.find_unmarked(root, SIZING) == (OLD, True)
    _unspent(root, NEW)
    assert unmarked_run.find_unmarked(root, SIZING) == (NEW, False)


def test_find_is_read_only_and_refuses_a_marked_or_other_sizings_run(root: Path) -> None:
    rd = _spent(root, OLD)
    assert unmarked_run.find_unmarked(root, SIZING) == (OLD, True)
    assert not (rd / halted_run.HALTED_FILE).exists()
    assert unmarked_run.find_unmarked(root, OTHER) is None
    halted_run.write_halt_marker(rd, halted="refusal", sizing_rel=SIZING)
    assert unmarked_run.find_unmarked(root, SIZING) is None


def test_find_skips_a_minted_only_shell_to_the_older_run(root: Path) -> None:
    _spent(root, OLD)
    _stage(root, NEW, stage="minted")
    assert unmarked_run.find_unmarked(root, SIZING) == (OLD, True)


def test_settle_of_an_unspent_run_writes_a_halt_and_resumes_it(root: Path) -> None:
    rd = _unspent(root, OLD)

    assert unmarked_run.settle_unmarked(root, SIZING, "s-me") == (unmarked_run.ACTION_RESUME, OLD)

    marker = halted_run.read_strict(rd)
    assert marker is not None and marker["status"] == halted_run.STATUS_HALTED


def test_settle_of_a_spent_run_closes_it_superseded_by_refire_for_the_caller_to_stamp(root: Path) -> None:
    rd = _spent(root, OLD)

    assert unmarked_run.settle_unmarked(root, SIZING, "s-me") == (unmarked_run.ACTION_SETTLED, OLD)

    marker = halted_run.read_strict(rd)
    assert marker is not None and marker["status"] == halted_run.STATUS_SUPERSEDED
    evidence = marker[halted_run.SUPERSEDED_EVIDENCE_FIELD]
    assert evidence["kind"] == halted_run.SUPERSEDED_BY_REFIRE and "successor" not in evidence
    assert halted_run.stamp_refire_successor(rd, NEW)
    assert halted_run.read_strict(rd)[halted_run.SUPERSEDED_EVIDENCE_FIELD]["successor"] == NEW
    assert unmarked_run.settle_unmarked(root, SIZING, "s-me") == (unmarked_run.ACTION_NONE, None)


def test_settle_leaves_a_live_run_and_a_live_other_owner_unmarked(root: Path, monkeypatch) -> None:
    from coordinator_core.session import liveness
    from coordinator_core.warm import live_runs

    rd = _spent(root, OLD)
    monkeypatch.setattr(live_runs, "run_is_live", lambda *_a, **_k: True)
    assert unmarked_run.settle_unmarked(root, SIZING, "s-me") == (unmarked_run.ACTION_NONE, None)
    assert not (rd / halted_run.HALTED_FILE).exists()

    monkeypatch.setattr(live_runs, "run_is_live", lambda *_a, **_k: False)
    _stage(root, OLD, owner="s-other")
    monkeypatch.setattr(liveness, "session_live", lambda sid: sid == "s-other")
    assert unmarked_run.settle_unmarked(root, SIZING, "s-me") == (unmarked_run.ACTION_NONE, None)
    assert not (rd / halted_run.HALTED_FILE).exists()

    monkeypatch.setattr(liveness, "session_live", lambda sid: False)
    assert unmarked_run.settle_unmarked(root, SIZING, "s-me") == (unmarked_run.ACTION_SETTLED, OLD)


def test_settle_with_no_run_answers_none(root: Path) -> None:
    assert unmarked_run.settle_unmarked(root, SIZING, "s-me") == (unmarked_run.ACTION_NONE, None)


def test_dispatch_emit_that_settles_a_spent_run_then_rebinds_stamps_the_run_id_it_finally_uses(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import op
    from coordinator_core.ops.dispatch_emit.tests.test_refire_two_halted_runs_one_sizing import (
        CALLER, OLDER_WARP, REL, STEM, _halt,
    )

    _halt(repo, OLDER_WARP, CALLER)
    spent = f"warp-{STEM}-20261112T200000-dddddd"

    stamped: list = []
    monkeypatch.setattr(unmarked_run, "settle_unmarked", lambda *_a: (unmarked_run.ACTION_SETTLED, spent))
    monkeypatch.setattr(halted_run, "stamp_refire_successor", lambda rd, rid: stamped.append((rd.name, rid)))
    monkeypatch.setattr(op, "_closed_for_fresh_refire", lambda *_a, **_k: False)

    reply = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)

    assert reply["run_id"] == OLDER_WARP
    assert stamped == [(spent, OLDER_WARP)]
