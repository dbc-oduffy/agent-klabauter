"""A wake never starts a refire waiter that a live run still holds, on both start paths."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import (
    ask_contract, blocker_check, co_tenant_owner, halted_run, live_run_writes, run_token, stage_wait, stranded_wait,
)

pytestmark = pytest.mark.complete

WAITER = "warp-w-20261222T163609-67271c"
BLOCKER = "warp-a-20261222T162222-ee61a2"
OTHER = "warp-c-20261222T162223-aa11bb"
SIZING = "state/sizings/waiter.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda session, minted: False)
    blocker_check._VERDICTS.clear()
    return root


@pytest.fixture
def resumed(monkeypatch: pytest.MonkeyPatch) -> list:
    seen: list = []
    monkeypatch.setattr(run_token, "_resume_woken", lambda root, waiters, ended: seen.extend(w["run_id"] for w in waiters))
    return seen


def _mint(root: Path, rid: str, writes: list) -> None:
    run_token.mint(root, rid, "x.mjs", marker=True, session_id=f"s-{rid[-6:]}", sizing_rel=f"state/sizings/{rid[-6:]}.yaml")
    ask_contract.record_dir(root, rid).mkdir(parents=True, exist_ok=True)
    ask_contract.write_run_stage(root, rid, "staged")
    staged = root / ask_contract.RUN_DIR_ROOT / rid
    staged.mkdir(parents=True, exist_ok=True)
    manifest = {"rows": [{"writes": writes}]}
    (staged / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    live_run_writes.index_stage(root, rid, manifest)


def _park(root: Path, **kwargs) -> None:
    assert stage_wait.park(root, WAITER, [BLOCKER], ["a.py"], sizing_rel=SIZING, **kwargs) is not None


def _assert_held_by_other(root: Path) -> None:
    record = stage_wait.read(root, WAITER)
    assert record["started"] is False
    assert record["typed_blockers"] == [{"kind": "run_end", "ref": OTHER}]
    assert record["blockers"] == [OTHER]
    assert record["overlap"] == {OTHER: {"paths": ["a.py"], "more": 0}}
    assert [b["ref"] for b in record["recovery_blockers"]] == [BLOCKER, OTHER]
    assert not stage_wait._path(root, WAITER).with_suffix(".started").exists()
    assert spool.list_pending(str(root)) == []


def test_waiter_is_held_on_a_live_overlap_and_starts_once_when_it_ends(repo, resumed) -> None:
    _mint(repo, BLOCKER, ["a.py"])
    _mint(repo, OTHER, ["a.py"])
    _park(repo)

    run_token.consume(repo, BLOCKER)

    assert resumed == []
    _assert_held_by_other(repo)

    run_token.consume(repo, OTHER)
    stage_wait.sweep_terminal(repo)

    assert resumed == [WAITER]
    assert stage_wait.read(repo, WAITER)["started"] is True


def test_waiter_with_no_other_overlap_starts_at_once(repo, resumed) -> None:
    _mint(repo, BLOCKER, ["a.py"])
    _mint(repo, OTHER, ["z.py"])
    _park(repo)

    run_token.consume(repo, BLOCKER)

    assert resumed == [WAITER]


def test_a_halt_landing_wake_starts_the_waiter_while_the_halted_token_is_live(repo) -> None:
    _mint(repo, BLOCKER, ["a.py"])
    _park(repo)

    woken = stage_wait.wake_on_end(repo, BLOCKER)

    assert run_token.is_live(repo, BLOCKER)
    assert [w["run_id"] for w in woken] == [WAITER]


@pytest.mark.parametrize("action", ["notify", "close_landed"])
def test_a_waiter_that_reruns_no_work_starts_beside_a_live_overlap(repo, action) -> None:
    _mint(repo, BLOCKER, ["a.py"])
    _mint(repo, OTHER, ["a.py"])
    _park(repo, resume_action=action)

    stage_wait.wake_on_end(repo, BLOCKER)

    assert stage_wait.read(repo, WAITER)["started"] is True


def test_the_idle_sweep_holds_the_waiter_too(repo) -> None:
    _mint(repo, BLOCKER, ["a.py"])
    _mint(repo, OTHER, ["a.py"])
    _park(repo)
    run_token.discard(repo, BLOCKER, wake=False)
    halted_run._write(ask_contract.record_dir(repo, BLOCKER), {"status": halted_run.STATUS_LANDED})

    stranded_wait.sweep(repo)

    _assert_held_by_other(repo)


@pytest.mark.parametrize("end", ["consumed", "halt_landed"])
def test_a_failed_overlap_read_starts_nothing_until_a_good_sweep(repo, resumed, monkeypatch, end) -> None:
    def boom(*args, **kwargs):
        raise OSError("unreadable")

    _mint(repo, BLOCKER, ["a.py"])
    _park(repo)

    with monkeypatch.context() as broken:
        broken.setattr(co_tenant_owner, "_live_footprints", boom)
        if end == "consumed":
            run_token.consume(repo, BLOCKER)
        else:
            halted_run._write(ask_contract.record_dir(repo, BLOCKER), {"status": halted_run.STATUS_HALTED})
            assert stage_wait.wake_on_end(repo, BLOCKER) == []

    record = stage_wait.read(repo, WAITER)
    assert record["started"] is False and record["typed_blockers"] == []
    assert resumed == [] and spool.list_pending(str(repo)) == []

    assert [w["run_id"] for w in stage_wait.sweep_terminal(repo)] == [WAITER]
    assert stage_wait.sweep_terminal(repo) == []


def test_a_re_held_blocker_keeps_its_evaluation_fields(repo) -> None:
    saved = {"kind": "file_state", "ref": "flag.txt", "expect": "absent"}
    (repo / "flag.txt").write_text("", encoding="utf-8")
    _park(repo)
    path = stage_wait._path(repo, WAITER)
    record = stage_wait.read(repo, WAITER)
    record.update(typed_blockers=[], blockers=[], recovery_blockers=[saved])
    stage_wait._write(path, record)

    assert stage_wait._start_cleared(repo, path, record) is None

    assert stage_wait.read(repo, WAITER)["typed_blockers"] == [saved]
