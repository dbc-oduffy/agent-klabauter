"""A held ask behind a run_end blocker stays held while that run has a live fire, whatever terminal marker exists."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import held
from coordinator_core.benchmarks import held_run_end_replay as replay
from coordinator_core.session_hub_path import hub_for_common


@pytest.fixture(autouse=True)
def _settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def _held_header(root: Path) -> dict:
    (root / ".git").mkdir(parents=True)
    replay._write_text(root / replay.SIZING, "schema: sizing-object\nname: r\nintent: r\n")
    spool_id = replay._hold(root)
    run_dir = root / "state" / "warp" / replay.RUN_ID
    replay._write(run_dir / "run.json", {})
    replay._write(run_dir / "halted.json", replay.OBSERVED_HALT)
    return {**dict(held.held_entries(root))[spool_id], "spool_id": spool_id}


def _write_fire(root: Path, *, state: str = "pending", reserved_at: float = 1.0) -> None:
    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    record = {"run_id": replay.RUN_ID, "state": state, "reserved_at": reserved_at, "pid": 0}
    (registry / "fire-1.json").write_text(json.dumps(record), encoding="utf-8")


def test_a_live_fire_after_the_marker_holds_the_entry(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    header = _held_header(root)
    _write_fire(root, reserved_at=4102444800.0)
    assert held.evaluate(root, header) == held.HELD


def test_a_live_fire_reserved_before_the_marker_holds_the_entry(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    header = _held_header(root)
    _write_fire(root, reserved_at=time.time() - 5)
    assert held.evaluate(root, header) == held.HELD


def test_a_finished_fire_does_not_hold_the_entry(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    header = _held_header(root)
    _write_fire(root, state="done")
    assert held.evaluate(root, header) == held.READY


def test_no_fire_record_releases_the_entry(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    header = _held_header(root)
    assert held.evaluate(root, header) == held.READY


def test_an_owner_still_holding_the_run_holds_the_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo"
    header = _held_header(root)
    run_dir = root / "state" / "warp" / replay.RUN_ID
    replay._write(run_dir / "halted.json", {**replay.OBSERVED_HALT, "revised_at": "2026-12-14T02:00:00Z"})
    replay._write(run_dir / "run-stage.json", {"stage": "staged", "last_activity_at": "2026-12-14T03:00:00Z"})
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda repo_root, run_id: True)
    assert held.evaluate(root, header) == held.HELD
