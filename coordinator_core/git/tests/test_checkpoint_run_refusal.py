"""resolve_checkpoint_run names the one condition that left no live run, and the run ids still in play."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.git import checkpoint_hunks as ch
from coordinator_core.ops.dispatch_emit import run_token

PLAN = "docs/plans/p.md"
SESSION = "sess-a"
SCRIPT = "scratch/warp/run.workflow.mjs"
MSG = f"checkpoint(wave 0): 1 row - C1\n\nCheckpoint-Plan: {PLAN}\nCheckpoint-Base: abc1234\n"


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _receipt(root: Path, script: str, plan: str) -> None:
    target = root / f"{script}.emitted.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"plan_relpath": plan}), encoding="utf-8")


def _mint(root: Path, run_id: str, *, session: str = SESSION, plan: str | None = PLAN) -> None:
    script = f"scratch/warp/{run_id}.workflow.mjs"
    if plan:
        _receipt(root, script, plan)
    run_token.mint(root, run_id, script, session_id=session)


def _halt(root: Path, run_id: str) -> None:
    marker = root / "state" / "warp" / run_id / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    later = time.time() + 5
    os.utime(marker, (later, later))


def test_a_resolved_run_has_no_condition(repo: Path) -> None:
    _mint(repo, "run-1")
    found = ch.resolve_checkpoint_run(repo, MSG, SESSION)
    assert (found.run_id, found.condition, found.candidates, found.reason) == ("run-1", "", (), "")
    assert ch.checkpoint_run_id(repo, MSG, SESSION) == "run-1"


def test_no_session_id(repo: Path) -> None:
    _mint(repo, "run-1")
    for sid in (None, ""):
        found = ch.resolve_checkpoint_run(repo, MSG, sid)
        assert found.run_id is None and "no session id" in found.condition and found.candidates == ()
        assert found.reason.startswith("run unresolved: ") and found.reason.endswith("candidate runs: none")


def test_message_names_no_plan(repo: Path) -> None:
    _mint(repo, "run-1")
    found = ch.resolve_checkpoint_run(repo, "checkpoint(wave 0): 1 row - C1\n", SESSION)
    assert found.run_id is None and "no Checkpoint-Plan" in found.condition


@pytest.mark.parametrize("trailer", ["Checkpoint-Run-Id:\n", "Checkpoint-Run-Id: a\nCheckpoint-Run-Id: b\n"])
def test_malformed_or_repeated_run_id_trailer(repo: Path, trailer: str) -> None:
    _mint(repo, "run-1")
    found = ch.resolve_checkpoint_run(repo, MSG + trailer, SESSION)
    assert found.run_id is None and "malformed or repeated Checkpoint-Run-Id" in found.condition


def test_no_live_run_record(repo: Path) -> None:
    found = ch.resolve_checkpoint_run(repo, MSG, SESSION)
    assert found.run_id is None and found.condition == "no live run record in this repo"
    assert found.candidates == ()


def test_no_run_owned_by_this_session_lists_the_live_runs(repo: Path) -> None:
    _mint(repo, "run-x", session="other-1")
    _mint(repo, "run-y", session="other-2")
    found = ch.resolve_checkpoint_run(repo, MSG, SESSION)
    assert found.run_id is None and "owned by this session" in found.condition
    assert sorted(found.candidates) == ["run-x", "run-y"]
    assert "run-x" in found.reason and "run-y" in found.reason


def test_no_run_with_the_requested_run_id(repo: Path) -> None:
    _mint(repo, "run-1")
    found = ch.resolve_checkpoint_run(repo, MSG + "Checkpoint-Run-Id: run-9\n", SESSION)
    assert found.run_id is None and "requested Checkpoint-Run-Id run-9" in found.condition
    assert found.candidates == ("run-1",)


def test_every_run_halted_since_its_token_was_minted(repo: Path) -> None:
    _mint(repo, "run-1")
    _halt(repo, "run-1")
    found = ch.resolve_checkpoint_run(repo, MSG, SESSION)
    assert found.run_id is None and "halted" in found.condition and found.candidates == ("run-1",)


def test_no_run_works_the_plan_names_each_candidates_own_plan(repo: Path) -> None:
    _mint(repo, "run-1", plan="docs/plans/other.md")
    _mint(repo, "run-2", plan=None)
    found = ch.resolve_checkpoint_run(repo, MSG, SESSION)
    assert found.run_id is None and "works the Checkpoint-Plan" in found.condition
    assert "run-1 works docs/plans/other.md" in found.condition and "run-2 works unknown" in found.condition
    assert sorted(found.candidates) == ["run-1", "run-2"]


def test_several_matches_pick_none_and_name_both(repo: Path) -> None:
    _mint(repo, "run-1")
    _mint(repo, "run-2")
    found = ch.resolve_checkpoint_run(repo, MSG, SESSION)
    assert found.run_id is None and "several" in found.condition
    assert sorted(found.candidates) == ["run-1", "run-2"]
    assert ch.checkpoint_run_id(repo, MSG, SESSION) is None


def test_unreadable_records_name_the_exception_type(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(root):
        raise PermissionError("denied")

    monkeypatch.setattr(run_token, "live_records", boom)
    found = ch.resolve_checkpoint_run(repo, MSG, SESSION)
    assert found.run_id is None and "PermissionError" in found.condition and "denied" not in found.reason


def test_more_than_ten_candidates_print_ten_and_a_count_and_the_tuple_is_whole(repo: Path) -> None:
    for n in range(12):
        _mint(repo, f"run-{n:02d}", session=f"other-{n}")
    found = ch.resolve_checkpoint_run(repo, MSG, SESSION)
    assert len(found.candidates) == 12
    assert "(and 2 more, 12 in all)" in found.reason
    assert sum(f"run-{n:02d}" in found.reason for n in range(12)) == 10
