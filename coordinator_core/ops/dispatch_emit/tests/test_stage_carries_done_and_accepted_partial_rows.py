"""A row an EM accepted as partial carries into the next stage; only a row with no recorded disposition is ROWS-DROPPED-WITHOUT-REASON."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage, run_accept_partial
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

PRIOR = "ask-20261015T000000-aaaaaa"
NEXT = "ask-20261015T000001-bbbbbb"


def _record(root: Path, run_id: str, **run) -> Path:
    home = record_dir(root, run_id)
    home.mkdir(parents=True, exist_ok=True)
    (home / "run.json").write_text(json.dumps(run), encoding="utf-8")
    return home


def _reasons(root: Path, record: Path, rows: dict):
    return ask_stage._unstaged_row_reasons(
        root=root, ran_premises={}, raw_by_id={rid: {"id": rid, "body": "a plan row\n"} for rid in rows},
        parse_exclusions=[], staged=set(), reported=set(),
        resume_snap=SimpleNamespace(reasons={}, kept_run=PRIOR), plan_posix="docs/plans/p.md", record=record, run_id=NEXT,
    )


@pytest.fixture
def world(tmp_path: Path):
    prior = _record(tmp_path, PRIOR)
    nxt = _record(tmp_path, NEXT, resumed_from=PRIOR)
    return tmp_path, prior, nxt


def test_a_row_accepted_as_partial_in_the_prior_run_carries_into_the_restage(world) -> None:
    root, prior, nxt = world
    run_accept_partial.record(prior, [{"chunk": "C3", "reason": "tests owed to C5"}], "2026-10-15T00:00:00Z")
    out = _reasons(root, nxt, {"C3": 1})
    assert out[0]["id"] == "C3" and "accepted as partial" in out[0]["reason"] and "tests owed to C5" in out[0]["reason"]


def test_a_row_accepted_as_partial_in_the_staging_run_itself_carries(world) -> None:
    root, _, nxt = world
    run_accept_partial.record(nxt, [{"chunk": "C4", "reason": "good enough"}], "2026-10-15T00:00:01Z")
    assert _reasons(root, nxt, {"C4": 1})[0]["id"] == "C4"


def test_an_undispositioned_row_still_refuses_even_beside_an_accepted_one(world) -> None:
    root, prior, nxt = world
    run_accept_partial.record(prior, [{"chunk": "C3", "reason": "ok"}], "2026-10-15T00:00:00Z")
    with pytest.raises(ask_stage.AskStageError, match="ROWS-DROPPED-WITHOUT-REASON") as exc:
        _reasons(root, nxt, {"C3": 1, "C9": 1})
    assert "C9" in str(exc.value) and "C3" not in str(exc.value).split("no recorded reason")[0].split("row(s)")[-1]
