"""`parked_overlap.held_by` names every live run holding a waiter and nothing else."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import (
    ask_contract, blocker_check, co_tenant_owner, halted_run, own_edit_journal, parked_overlap, run_token, stage_wait,
)

WAITER = "warp-w-20261222T163609-67271c"
FOOT = "warp-f-20261222T162222-ee61a2"
EDIT = "warp-e-20261222T162223-aa11bb"
WRITES = ["a.py", "b.py"]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda session, minted: False)
    blocker_check._VERDICTS.clear()
    _mint(root, WAITER)
    return root


def _mint(root: Path, rid: str, *, stage: str = "staged", writes=(), edits=()) -> None:
    hexpart = rid.rsplit("-", 1)[-1]
    run_token.mint(root, rid, "x.mjs", marker=True, session_id=f"s-{hexpart}", sizing_rel=f"state/sizings/{hexpart}.yaml")
    rdir = ask_contract.record_dir(root, rid)
    rdir.mkdir(parents=True, exist_ok=True)
    ask_contract.write_run_stage(root, rid, stage)
    if writes:
        staged = root / ask_contract.RUN_DIR_ROOT / rid
        staged.mkdir(parents=True, exist_ok=True)
        (staged / "manifest.json").write_text(json.dumps({"rows": [{"writes": list(writes)}]}), encoding="utf-8")
    for path in edits:
        own_edit_journal.append(rdir, path, own_edit_journal.KIND_WRITE, "", "x\n")


def _record(*blockers: str, **extra) -> dict:
    typed = [{"kind": "run_end", "ref": b} for b in blockers]
    return {"run_id": WAITER, "writes": WRITES, "typed_blockers": typed, "blockers": list(blockers), **extra}


def _held(root: Path, record: dict | None = None, **kwargs) -> dict:
    return {row["ref"]: row for row in parked_overlap.held_by(root, WAITER, record or _record(), **kwargs)}


def _halt(root: Path, rid: str, **fields) -> None:
    path = ask_contract.record_dir(root, rid) / halted_run.HALTED_FILE
    path.write_text(json.dumps({"status": halted_run.STATUS_HALTED, "halted": "commit", **fields}), encoding="utf-8")


def test_a_footprint_overlap_and_a_journal_only_overlap_are_both_returned(repo) -> None:
    _mint(repo, FOOT, writes=["a.py", "z.py"])
    _mint(repo, EDIT, edits=["b.py"])

    assert parked_overlap.held_by(repo, WAITER, _record()) == [
        {"kind": "run_end", "ref": EDIT, "state": "live", "paths": ["b.py"]},
        {"kind": "run_end", "ref": FOOT, "state": "live", "paths": ["a.py"]},
    ]


def test_no_overlap_and_no_blocker_is_free(repo) -> None:
    _mint(repo, FOOT, writes=["z.py"])
    assert parked_overlap.held_by(repo, WAITER, _record()) == []


@pytest.mark.parametrize("kwargs, extra", [({"ended": [FOOT]}, {}), ({}, {"proceeded_without": [FOOT]})])
def test_ended_and_proceeded_without_never_hold(repo, kwargs, extra) -> None:
    _mint(repo, FOOT, writes=["a.py"])
    assert _held(repo, _record(FOOT, **extra), **kwargs) == {}


def test_a_run_that_is_no_longer_live_does_not_hold(repo) -> None:
    _mint(repo, FOOT, writes=["a.py"])
    run_token.consume(repo, FOOT)
    assert _held(repo) == {}


def test_chain_kin_does_not_hold(repo) -> None:
    _mint(repo, f"{WAITER}-r2", writes=["a.py"])
    assert _held(repo) == {}


def test_a_withheld_path_does_not_hold(repo, monkeypatch) -> None:
    _mint(repo, FOOT, writes=["a.py"])
    monkeypatch.setattr(co_tenant_owner, "_run_withholds_path", lambda root, rid, path: True)
    assert _held(repo) == {}


def test_a_terminal_run_does_not_hold(repo) -> None:
    _mint(repo, FOOT, writes=["a.py"])
    _halt(repo, FOOT, status=halted_run.STATUS_LANDED)
    assert _held(repo) == {}


def test_a_halted_run_read_not_live_does_not_hold(repo, monkeypatch) -> None:
    _mint(repo, FOOT, writes=["a.py"])
    _halt(repo, FOOT)
    monkeypatch.setattr(co_tenant_owner, "holder_liveness", lambda root, rid, fresh=False: co_tenant_owner.NOT_LIVE)
    assert _held(repo) == {}


def test_a_run_whose_owner_session_is_positively_dead_does_not_hold(repo, monkeypatch) -> None:
    _mint(repo, EDIT, edits=["a.py"])
    monkeypatch.setattr(blocker_check, "_host_dead_basis", lambda root, rid: ("s", "host-gone"))
    assert _held(repo) == {}


def test_a_minted_run_holds_only_once_it_has_edited(repo) -> None:
    _mint(repo, FOOT, stage="minted", writes=["a.py"])
    assert _held(repo) == {}

    own_edit_journal.append(ask_contract.record_dir(repo, FOOT), "a.py", own_edit_journal.KIND_WRITE, "", "x\n")
    assert list(_held(repo)) == [FOOT]


def test_a_parked_run_holds_only_once_it_has_edited(repo) -> None:
    _mint(repo, FOOT, writes=["a.py"])
    stage_wait.park(repo, FOOT, [EDIT], ["a.py"])
    assert _held(repo) == {}


def test_a_run_waiting_on_the_waiter_does_not_hold_it(repo) -> None:
    _mint(repo, FOOT, writes=["a.py"], edits=["a.py"])
    stage_wait.park(repo, FOOT, [WAITER], ["a.py"])
    assert _held(repo) == {}


def test_a_halted_dropped_blocker_is_not_held_on_again(repo) -> None:
    _mint(repo, FOOT, writes=["a.py"])
    _mint(repo, EDIT)
    _halt(repo, FOOT)
    record = _record(recovery_blockers=[{"kind": "run_end", "ref": FOOT}, {"kind": "run_end", "ref": EDIT}])

    assert list(_held(repo, record, ended=[EDIT])) == []


def test_a_dropped_blocker_that_is_live_counts_and_a_resumed_one_too(repo) -> None:
    _mint(repo, EDIT)
    record = _record(recovery_blockers=[{"kind": "run_end", "ref": EDIT}])
    assert _held(repo, record)[EDIT]["state"] == "live"

    _halt(repo, EDIT, status=halted_run.STATUS_RESUMED)
    assert list(_held(repo, record)) == [EDIT]


def test_an_evaluator_failure_is_pending_and_a_failed_footprint_read_keeps_the_blockers(repo, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise OSError("unreadable")

    monkeypatch.setattr(blocker_check, "evaluate", boom)
    monkeypatch.setattr(co_tenant_owner, "_live_footprints", boom)
    assert parked_overlap.held_by(repo, WAITER, _record(FOOT)) == [
        {"kind": "run_end", "ref": FOOT, "state": "pending", "paths": []}
    ]
