"""workflow.revise stop_after=plan on a staged run: the reply names a parked same-lineage successor, and the
emit path fired with its reserved id parks after plan instead of staging."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract as ac, ask_stage, op, requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import PLAN as STAGEABLE_PLAN, PLAN_REL as STAGEABLE_REL
from coordinator_core.ops.dispatch_emit.tests.test_revise_reused_sizing import REL, _bound, repo as _sizing_repo  # noqa: F401


@pytest.fixture
def repo(_sizing_repo: Path) -> Path:
    (_sizing_repo / STAGEABLE_REL).parent.mkdir(parents=True, exist_ok=True)
    (_sizing_repo / STAGEABLE_REL).write_text(STAGEABLE_PLAN, encoding="utf-8", newline="\n")
    return _sizing_repo


def _revise_staged(repo: Path) -> dict:
    (repo / REL).write_text((repo / REL).read_text(encoding="utf-8").replace("tshirt: XS", "tshirt: M"), encoding="utf-8")
    _bound(repo, "run-one", ask="first ask")
    (rl.run_dir(repo, "run-one") / "manifest.json").write_text("{}", encoding="utf-8")
    reply = rl._handler({"run_id": "run-one", "stop_after": "plan", "from": "em-1"}, repo_root=repo)
    assert reply["ok"] is True, reply
    return reply


def test_reply_names_successor_park_source_and_a_preminted_fire_call(repo) -> None:
    reply = _revise_staged(repo)
    succ = reply["successor"]
    assert reply["stop_after"] == "plan"
    assert reply["park_source"] == {"run_id": succ, "from": "em-1", "inherited": False}
    assert ac.stop_after_source(repo, succ) == reply["park_source"]
    assert ac.stop_after_source(repo, "run-one") is None
    call = reply["next"]["call"]
    args = json.loads(call.split("args: ", 1)[1][:-2])
    assert args["preminted_run_id"] == succ and args["stop_after"] == "plan" and args["sizing"] == REL
    assert "resume_in_place" not in call and "resume_run_id" not in call


def test_successor_id_is_a_shape_the_emit_path_accepts(repo) -> None:
    succ = _revise_staged(repo)["successor"]
    assert op._preminted_run_id(succ, REL) == succ


def test_emit_path_with_the_reserved_id_parks_after_plan(repo) -> None:
    succ = _revise_staged(repo)["successor"]
    reply = ask_stage._handler({"run_id": succ, "plan_path": STAGEABLE_REL, "writes": []}, repo_root=repo)
    assert reply[ac.PARKED_REPLY_KEY] == ac.STOP_AFTER_PLAN and reply["plan_path"] == STAGEABLE_REL
    assert reply[ac.PARK_SOURCE_REPLY_KEY] == {"from": "em-1", "inherited": False, "run_id": succ}


def test_repeat_revise_returns_the_same_successor(repo) -> None:
    first = _revise_staged(repo)["successor"]
    again = rl._handler({"run_id": "run-one", "stop_after": "plan", "from": "em-1"}, repo_root=repo)
    assert again["successor"] == first


def test_the_parked_successor_is_found_from_the_staged_runs_pointers_without_listing_a_folder(repo, monkeypatch) -> None:
    first = _revise_staged(repo)["successor"]
    run = rl.read_run(rl.run_dir(repo, "run-one"))
    assert first in run[rl.SUCCESSORS_FIELD]

    def refuse(*_a, **_k):
        raise AssertionError("a run folder was listed")

    for name in ("glob", "rglob", "iterdir"):
        monkeypatch.setattr(Path, name, refuse)
    assert rl._parked_successor_of(repo, "run-one", run) == first


def test_a_lookalike_run_the_staged_run_does_not_record_is_not_taken_for_its_successor(repo) -> None:
    first = _revise_staged(repo)["successor"]
    run = rl.read_run(rl.run_dir(repo, "run-one"))
    stray = first[:-1] + ("a" if first[-1] != "a" else "b")
    rl.start(repo, stray, resumed_from="run-one")
    ac.write_stop_after_marker(rl.run_dir(repo, stray), "plan", "em-1")
    other = {**run, rl.SUCCESSORS_FIELD: [], rl.CONTINUED_BY_FIELD: None}
    assert rl._parked_successor_of(repo, "run-one", other) is None
    assert rl._parked_successor_of(repo, "run-one", run) == first


def test_a_successor_that_staged_is_not_returned_again(repo) -> None:
    first = _revise_staged(repo)["successor"]
    (rl.run_dir(repo, first) / "manifest.json").write_text("{}", encoding="utf-8")
    assert rl._parked_successor_of(repo, "run-one", rl.read_run(rl.run_dir(repo, "run-one"))) is None


def test_staged_run_itself_is_not_parked_by_the_revise(repo) -> None:
    _revise_staged(repo)
    assert not ac.stop_after_plan_live(ac.record_dir(repo, "run-one"))
