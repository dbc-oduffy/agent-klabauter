"""run_token.discard and the dispatch.release_run_token op."""

from __future__ import annotations

import pytest

from coordinator_core import warp_live
from coordinator_core.ipc import get_op_handler
from coordinator_core.ops.dispatch_emit import release_run_token, run_token
from pathlib import Path

SIZING = "state/sizings/s.yaml"


def _repo(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def _mint(repo, run_id: str = "ask-1") -> str:
    return run_token.mint(repo, run_id, "scratch/w.mjs", session_id="s1", sizing_rel=SIZING)


def test_discard_returns_record_and_removes_unclaimed_file(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    path = run_token._record_path(repo, "ask-1")
    record = run_token.discard(repo, "ask-1")
    assert record["session_id"] == "s1"
    assert not path.exists()
    assert run_token.discard(repo, "ask-1") is None


def test_discard_leaves_a_claimed_file(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    token = _mint(repo)
    assert run_token.redeem(repo, "ask-1", token, "scratch/w.mjs")
    claimed = run_token._record_path(repo, "ask-1", claimed=True)
    assert run_token.discard(repo, "ask-1") is None
    assert claimed.exists()


def test_discard_malformed_id_returns_none(tmp_path: Path) -> None:
    assert run_token.discard(_repo(tmp_path), "../x") is None


def test_handler_round_trip(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    handler = release_run_token._handler
    reply = handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["ok"] is True and reply["released"] is True
    assert set(reply["record"]) == {"session_id", "sizing_rel", "minted_at"}
    assert reply["record"]["sizing_rel"] == SIZING
    assert "sha256" not in reply["record"]
    assert not run_token.is_live(repo, "ask-1")
    assert warp_live.live_run_for_sizing(repo, SIZING) is None
    again = handler({"run_id": "ask-1"}, repo_root=repo)
    assert again["ok"] is True and again["released"] is False and again["record"] is None


def test_handler_names_token_and_index_entry_removed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["token_removed"] is True
    assert reply["index_entry_removed"] is True
    again = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert again["released"] is False and again["index_entry_removed"] is False


def test_handler_reports_index_only_release(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    run_token.discard(repo, "ask-1")
    from coordinator_core.ops.dispatch_emit import live_run_index

    assert live_run_index.add(repo, "ask-1", 1.0)
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["released"] is True and reply["token_removed"] is False
    assert reply["index_entry_removed"] is True and reply["record"] is None


@pytest.mark.parametrize("params", [{}, {"run_id": ""}, {"run_id": 7}, {"run_id": None}])
def test_handler_refuses_bad_run_id_and_removes_nothing(tmp_path: Path, params) -> None:
    repo = _repo(tmp_path)
    _mint(repo)
    reply = release_run_token._handler(params, repo_root=repo)
    assert reply["ok"] is False and "run_id" in reply["error"]
    assert run_token.is_live(repo, "ask-1")


def test_handler_without_repo_root_errors() -> None:
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=None)
    assert reply["ok"] is False and "repo_root" in reply["error"]


def test_handler_reachable_through_get_op_handler() -> None:
    assert get_op_handler(release_run_token.OP_NAME) is release_run_token._handler


def _run_dir(repo, run_id: str = "ask-1", stage: str = "staged") -> Path:
    import json

    rec = repo / "state" / "warp" / run_id
    rec.mkdir(parents=True)
    (rec / "run-stage.json").write_text(json.dumps({"stage": stage, "session_id": "s1"}), encoding="utf-8")
    (rec / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    return rec


def _patch_idle(monkeypatch, *, fire: bool = False, owner: bool = False) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: fire)
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: owner)


def test_release_of_stopped_run_writes_abandoned_marker_and_halted_release_accepts(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run, release_halted_path

    repo = _repo(tmp_path)
    rec = _run_dir(repo)
    _mint(repo)
    _patch_idle(monkeypatch)
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["abandoned_marked"] is True
    marker = halted_run.read_strict(rec)
    assert marker["status"] == halted_run.STATUS_HALTED and marker["halted"] == "abandoned"
    out = release_halted_path.release_path(repo, "ask-1", "x/y.txt", "r")
    assert "neither halted nor landed" not in out.get("error", "")


@pytest.mark.parametrize("fire,owner", [(True, False), (False, True)])
def test_release_of_executing_run_writes_no_marker(tmp_path: Path, monkeypatch, fire: bool, owner: bool) -> None:
    repo = _repo(tmp_path)
    rec = _run_dir(repo)
    _mint(repo)
    _patch_idle(monkeypatch, fire=fire, owner=owner)
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["released"] is True and reply["abandoned_marked"] is False
    assert not (rec / "halted.json").exists()
