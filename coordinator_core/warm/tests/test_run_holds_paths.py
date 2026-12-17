"""Tests for live_runs.run_holds_paths: halted marker over run-stage, owner verdict, doubt held."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.warm import live_runs
from coordinator_core.warm.owner_liveness import OwnerVerdict

pytestmark = pytest.mark.complete

RUN = "warp-x-20261216T000000-abc123"


def _write(root: Path, name: str, data: dict) -> None:
    d = root / "state" / "warp" / RUN
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_never_started(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_runs, "_never_started", lambda *a, **k: False)
    monkeypatch.setattr(live_runs, "_minted_without_fire_past_grace", lambda *a, **k: False)


def _owner(monkeypatch: pytest.MonkeyPatch, state: str, basis: str = "b") -> None:
    monkeypatch.setattr(live_runs, "_owner_state", lambda *a, **k: (state, basis))


@pytest.mark.parametrize("status", ["closed", "halted", "landed", "superseded", "resumed"])
def test_ended_marker_over_staged_releases(tmp_path, monkeypatch, status):
    _write(tmp_path, "run-stage.json", {"stage": "staged"})
    _write(tmp_path, "halted.json", {"status": status})
    _owner(monkeypatch, "live")
    assert live_runs.run_holds_paths(tmp_path, RUN) == (False, "halted-marker")


@pytest.mark.parametrize("stage", ["halted", "complete", "landed"])
def test_terminal_stage_releases(tmp_path, monkeypatch, stage):
    _write(tmp_path, "run-stage.json", {"stage": stage})
    _owner(monkeypatch, "live")
    assert live_runs.run_holds_paths(tmp_path, RUN) == (False, "terminal-stage")


def test_minted_never_started_releases(tmp_path, monkeypatch):
    _write(tmp_path, "run-stage.json", {"stage": "minted"})
    monkeypatch.setattr(live_runs, "_minted_without_fire_past_grace", lambda *a, **k: True)
    _owner(monkeypatch, "live")
    assert live_runs.run_holds_paths(tmp_path, RUN) == (False, "never-started")


def test_dead_owner_releases(tmp_path, monkeypatch):
    _write(tmp_path, "run-stage.json", {"stage": "staged", "session_id": "s"})
    _owner(monkeypatch, "dead")
    assert live_runs.run_holds_paths(tmp_path, RUN) == (False, "owner-dead")


def test_live_owner_holds_with_basis(tmp_path, monkeypatch):
    _write(tmp_path, "run-stage.json", {"stage": "staged", "session_id": "s"})
    _owner(monkeypatch, "live", "pid+birth")
    assert live_runs.run_holds_paths(tmp_path, RUN) == (True, "pid+birth")


def test_unknown_owner_holds(tmp_path, monkeypatch):
    _write(tmp_path, "run-stage.json", {"stage": "staged", "session_id": "s"})
    _owner(monkeypatch, "unknown")
    assert live_runs.run_holds_paths(tmp_path, RUN) == (True, "owner-unknown")


def test_owner_alive_verdict_drives_result(tmp_path, monkeypatch):
    from coordinator_core.warm import owner_liveness

    _write(tmp_path, "run-stage.json", {"stage": "staged", "session_id": "s"})
    monkeypatch.setattr(live_runs, "_owner_inputs", lambda *a, **k: ([], None))
    monkeypatch.setattr(owner_liveness, "owner_alive", lambda **k: OwnerVerdict("dead", "gone"))
    assert live_runs.run_holds_paths(tmp_path, RUN) == (False, "owner-dead")
    monkeypatch.setattr(owner_liveness, "owner_alive", lambda **k: OwnerVerdict("unknown", "none"))
    assert live_runs.run_holds_paths(tmp_path, RUN) == (True, "owner-unknown")


def test_missing_stage_and_no_marker_holds(tmp_path):
    assert live_runs.run_holds_paths(tmp_path, RUN) == (True, "unreadable")


def test_exception_holds(tmp_path, monkeypatch):
    _write(tmp_path, "run-stage.json", {"stage": "staged"})

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(live_runs, "_owner_state", boom)
    assert live_runs.run_holds_paths(tmp_path, RUN) == (True, "error")
