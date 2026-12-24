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


def _patch_idle(monkeypatch, *, fire: bool = False, owner: "bool | None" = False) -> None:
    """owner True is a live verdict, False a positively dead one, None an unknown (no-signal) owner."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.warm import live_runs, owner_liveness

    state = "unknown" if owner is None else ("live" if owner else "dead")
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id: fire)
    monkeypatch.setattr(live_runs, "_owner_live", lambda sid, memo=None: bool(owner))
    monkeypatch.setattr(live_runs, "_owner_inputs", lambda *a, **k: ([], None))
    monkeypatch.setattr(owner_liveness, "owner_alive", lambda **k: owner_liveness.OwnerVerdict(state, "test"))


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


def test_release_of_unknown_owner_run_writes_no_marker(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    rec = _run_dir(repo)
    _mint(repo)
    _patch_idle(monkeypatch, owner=None)
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["released"] is True and reply["abandoned_marked"] is False
    assert not (rec / "halted.json").exists()


def test_release_with_nothing_to_release_still_marks_a_dead_owner_run_abandoned(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    repo = _repo(tmp_path)
    rec = _run_dir(repo)
    _patch_idle(monkeypatch)
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["released"] is False and reply["abandoned_marked"] is True
    assert halted_run.read_strict(rec)["halted"] == "abandoned"


def test_release_with_nothing_to_release_marks_the_a8a776_shape_through_the_production_predicate(tmp_path: Path) -> None:
    """No stubbed liveness: staged, an old started_at, no session, fire, token or marker."""
    import json

    repo = _repo(tmp_path)
    rec = repo / "state" / "warp" / "ask-1"
    rec.mkdir(parents=True)
    (rec / "run-stage.json").write_text(json.dumps({"stage": "staged", "started_at": "2026-12-15T15:19:00Z"}), encoding="utf-8")
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["released"] is False and reply["abandoned_marked"] is True
    assert json.loads((rec / "halted.json").read_text(encoding="utf-8"))["halted"] == "abandoned"


@pytest.mark.parametrize("fire,owner", [(True, False), (False, True)])
def test_release_with_nothing_to_release_leaves_a_live_run_unmarked(tmp_path: Path, monkeypatch, fire: bool, owner: bool) -> None:
    repo = _repo(tmp_path)
    rec = _run_dir(repo)
    _patch_idle(monkeypatch, fire=fire, owner=owner)
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["abandoned_marked"] is False
    assert not (rec / "halted.json").exists()


@pytest.mark.parametrize("fire,owner", [(True, False), (False, True)])
def test_release_of_executing_run_writes_no_marker(tmp_path: Path, monkeypatch, fire: bool, owner: bool) -> None:
    repo = _repo(tmp_path)
    rec = _run_dir(repo)
    _mint(repo)
    _patch_idle(monkeypatch, fire=fire, owner=owner)
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["released"] is True and reply["abandoned_marked"] is False
    assert not (rec / "halted.json").exists()


def _orphan_staged(tmp_path: Path, monkeypatch, *, owner_live: bool = False, fire: bool = False):
    """A staged run whose recorded owner session is dead (or live), parked behind a blocker, with a waiter blocked on it."""
    from coordinator_core.ops.dispatch_emit import stage_wait

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    repo = _repo(tmp_path)
    rec = _run_dir(repo)
    _patch_idle(monkeypatch, fire=fire)
    monkeypatch.setattr("coordinator_core.session.liveness.session_live", lambda sid, cwd=None: owner_live)
    assert stage_wait.park(repo, "ask-1", ["blocker-run"], [], session_id="s1") is not None
    assert stage_wait.park(repo, "waiter-run", ["ask-1"], [], session_id="s2", sizing_rel=SIZING) is not None
    return repo, rec


def test_orphan_staged_dead_driver_releases_its_stage_wait(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit import stage_wait

    repo, _ = _orphan_staged(tmp_path, monkeypatch)
    (repo / SIZING).parent.mkdir(parents=True, exist_ok=True)
    (repo / SIZING).write_text("deliverable_id: dlv-w\n", encoding="utf-8")
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["ok"] is True and reply["released"] is True and reply["stage_wait_removed"] is True
    assert reply["abandoned_marked"] is True
    assert stage_wait.read(repo, "ask-1") is None
    assert stage_wait.read(repo, "waiter-run")["started"] is True
    assert len(spool.list_pending(str(repo))) == 1
    again = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert again["released"] is False and again["stage_wait_removed"] is False


@pytest.mark.parametrize("variant", ["live_owner", "live_fire", "held", "no_owner_record"])
def test_orphan_staged_keeps_the_stage_wait_unless_the_driver_is_positively_dead(tmp_path: Path, monkeypatch, variant) -> None:
    import json

    from coordinator_core.ops.dispatch_emit import stage_wait
    from coordinator_core.ops.dispatch_emit.run_hold import HELD_FILE

    repo, rec = _orphan_staged(tmp_path, monkeypatch, owner_live=variant == "live_owner", fire=variant == "live_fire")
    if variant == "held":
        (rec / HELD_FILE).write_text(json.dumps({
            "holder_session": "pm", "pm_turn_ref": "t", "release_condition": "x", "held_at": "2026-12-11T00:00:00Z"}), encoding="utf-8")
    if variant == "no_owner_record":
        (rec / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["stage_wait_removed"] is False and reply["released"] is False
    assert stage_wait.read(repo, "ask-1") is not None, variant


@pytest.mark.parametrize("owner", [False, True])
def test_only_a_release_that_marks_abandoned_commits_the_run_record(tmp_path: Path, monkeypatch, owner: bool) -> None:
    from coordinator_core.ops.dispatch_emit import run_record_set

    repo = _repo(tmp_path)
    _run_dir(repo)
    _patch_idle(monkeypatch, owner=owner)
    calls = []
    landed = {"sha": "abc", "paths": ["state/warp/ask-1/run.json"]}
    monkeypatch.setattr(run_record_set, "commit_run_record", lambda *a: calls.append(a[2]) or landed)
    reply = release_run_token._handler({"run_id": "ask-1"}, repo_root=repo)
    assert reply["abandoned_marked"] is not owner
    assert reply.get("record_commit") == (None if owner else landed)
    assert calls == ([] if owner else ["ask-1"])
