"""A stage-wait refire that is retryable (`obstructed`, `held`) is told to the waiter's owner once; `spooled` keeps its single existing notice."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import halt_pauses, run_token, stage_wait, unlanded_ask
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

SIZING = "state/sizings/waiter.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    write_checkout_head(root)
    (root / SIZING).parent.mkdir(parents=True, exist_ok=True)
    (root / SIZING).write_text("deliverable_id: dlv-waiter\n", encoding="utf-8")
    stage_wait.park(root, "waiter", ["b1"], [], session_id="s1", sizing_rel=SIZING)
    return root


@pytest.fixture
def wakes(monkeypatch: pytest.MonkeyPatch) -> list:
    sent: list = []
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: [])
    monkeypatch.setattr(unlanded_ask, "_wake", lambda target, entry: sent.append((target, entry)) or True)
    return sent


def _refuse_spool(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*a, **k):
        raise OSError("spool unwritable")

    monkeypatch.setattr(spool, "spool_ask", refuse)


def test_a_spooled_refire_sends_exactly_the_existing_resume_notice(repo, wakes) -> None:
    run_token._wake_stage_waiters(repo, "b1")
    assert len(spool.list_pending(str(repo))) == 1
    assert [target for target, _ in wakes] == ["s1"]
    assert "woken by the engine" in wakes[0][1]["line"] and "not started" in wakes[0][1]["line"]
    assert "retry_notice" not in stage_wait.read(repo, "waiter")


def test_an_obstructed_refire_tells_the_owner_once_across_sweeps(repo, wakes, monkeypatch) -> None:
    _refuse_spool(monkeypatch)
    run_token._wake_stage_waiters(repo, "b1")
    assert len(wakes) == 1
    target, entry = wakes[0]
    assert target == "s1"
    assert "waiter" in entry["line"] and "obstructed" in entry["line"]
    assert entry["call"] == halt_pauses.resume_command_for("waiter")
    assert stage_wait.read(repo, "waiter")["retry_notice"]["outcome"] == "obstructed"
    assert [w["run_id"] for w in run_token.sweep_terminal_waiters(repo)] == ["waiter"]
    assert len(wakes) == 1


def test_a_held_refire_tells_the_owner_once_across_sweeps(repo, wakes, monkeypatch) -> None:
    monkeypatch.setattr(run_token, "_start_barred", lambda root, run_id: run_token.REFIRE_HELD)
    run_token._wake_stage_waiters(repo, "b1")
    run_token.sweep_terminal_waiters(repo)
    run_token.sweep_terminal_waiters(repo)
    assert len(wakes) == 1
    assert "held" in wakes[0][1]["line"]
    assert stage_wait.read(repo, "waiter")["retry_notice"]["outcome"] == "held"


def test_a_changed_outcome_is_told_again(repo, wakes, monkeypatch) -> None:
    monkeypatch.setattr(run_token, "_start_barred", lambda root, run_id: run_token.REFIRE_HELD)
    run_token._wake_stage_waiters(repo, "b1")
    assert len(wakes) == 1
    monkeypatch.setattr(run_token, "_start_barred", lambda root, run_id: None)
    _refuse_spool(monkeypatch)
    run_token.sweep_terminal_waiters(repo)
    assert len(wakes) == 2
    assert "obstructed" in wakes[1][1]["line"]


def test_the_owner_walk_falls_through_to_the_repo_em_and_a_failed_delivery_stops_it(repo, monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: ["em1", "em2"])

    def wake(target, entry):
        calls.append(target)
        return {"s1": False, "em1": True}[target]

    monkeypatch.setattr(unlanded_ask, "_wake", wake)
    _refuse_spool(monkeypatch)
    run_token._wake_stage_waiters(repo, "b1")
    assert calls == ["s1", "em1"]
    assert stage_wait.read(repo, "waiter")["retry_notice"]["target"] == "em1"


def test_a_failed_delivery_stops_the_walk_and_a_raising_bridge_never_fails_the_wake(repo, monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda root: ["em1"])
    monkeypatch.setattr(unlanded_ask, "_wake", lambda target, entry: calls.append(target) or None)
    _refuse_spool(monkeypatch)
    run_token._wake_stage_waiters(repo, "b1")
    assert calls == ["s1"]

    def boom(target, entry):
        raise RuntimeError("bridge down")

    monkeypatch.setattr(unlanded_ask, "_wake", boom)
    stage_wait.reopen_start(repo, "waiter")
    run_token.sweep_terminal_waiters(repo)


@pytest.mark.auto_resume_live
def test_a_waiter_without_a_date_after_24_december_starts_nothing_and_its_owner_is_told_once(repo, wakes) -> None:
    run_token._wake_stage_waiters(repo, "b1")
    run_token.sweep_terminal_waiters(repo)
    assert spool.list_pending(str(repo)) == []
    assert len(wakes) == 1 and "does not restart it" in wakes[0][1]["line"]
