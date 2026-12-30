"""A terminal marker outranks a run-stage owner that went quiet before it: the held entry releases; owner activity after the marker, or a live fire, still holds."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, held
from coordinator_core.benchmarks import held_run_end_replay as replay
from coordinator_core.session_hub_path import hub_for_common

MARKER_AT = "2026-12-14T02:04:44.600000Z"
BEFORE = "2026-12-14T02:04:42Z"
AFTER = "2026-12-14T02:10:00Z"
BLOCKER = {"kind": "run_end", "ref": replay.RUN_ID}


@pytest.fixture(autouse=True)
def _settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda repo_root, run_id: True)


def _run_dir(root: Path) -> Path:
    return root / "state" / "warp" / replay.RUN_ID


def _stage(root: Path, activity: str | None) -> None:
    stage = {"stage": "staged", "phase": "executing"}
    if activity is not None:
        stage["last_activity_at"] = activity
    replay._write(_run_dir(root) / "run-stage.json", stage)


def _setup(root: Path, marker: dict, activity: str | None) -> dict:
    (root / ".git").mkdir(parents=True)
    replay._write_text(root / replay.SIZING, "schema: sizing-object\nname: r\nintent: r\n")
    spool_id = replay._hold(root)
    replay._write(_run_dir(root) / "run.json", {})
    replay._write(_run_dir(root) / "halted.json", marker)
    _stage(root, activity)
    return {**dict(held.held_entries(root))[spool_id], "spool_id": spool_id}


def _superseded() -> dict:
    return {
        "status": "superseded",
        "halted": "review_blocked",
        "sizing_rel": replay.OBSERVED_HALT["sizing_rel"],
        "superseded_evidence": {"kind": "superseded_by_refire", "at": MARKER_AT},
    }


def _halted() -> dict:
    return {**replay.OBSERVED_HALT, "revised_at": MARKER_AT}


def _write_fire(root: Path) -> None:
    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    record = {"run_id": replay.RUN_ID, "state": "pending", "reserved_at": time.time() - 5, "pid": 0}
    (registry / "fire-1.json").write_text(json.dumps(record), encoding="utf-8")


def test_an_owner_quiet_since_before_a_superseded_marker_releases_the_entry(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    header = _setup(root, _superseded(), BEFORE)
    assert held._owner_halted(root, BLOCKER) is True
    assert held.evaluate(root, header) == held.READY


def test_an_owner_that_stamped_after_the_marker_still_holds_the_entry(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    header = _setup(root, _halted(), AFTER)
    assert held.evaluate(root, header) == held.HELD
    replay._write(_run_dir(root) / "halted.json", _superseded())
    assert held._owner_halted(root, BLOCKER) is False


def test_a_live_fire_holds_even_when_the_owner_is_stale(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    header = _setup(root, _halted(), BEFORE)
    _write_fire(root)
    assert held.evaluate(root, header) == held.HELD
    replay._write(_run_dir(root) / "halted.json", _superseded())
    assert held._owner_halted(root, BLOCKER) is False


def test_revised_at_stands_in_when_the_marker_has_no_evidence_time(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _setup(root, _halted(), BEFORE)
    assert held._owner_halted(root, BLOCKER) is True


def test_a_rewritten_marker_file_does_not_release_a_later_owner(tmp_path: Path) -> None:
    """The mtime is only the last resort: a marker with a recorded transition time ignores it."""
    root = tmp_path / "repo"
    _setup(root, _halted(), AFTER)
    (_run_dir(root) / "halted.json").touch()
    assert held._owner_halted(root, BLOCKER) is False


def test_a_marker_with_no_time_falls_back_to_its_mtime(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _setup(root, dict(replay.OBSERVED_HALT), BEFORE)
    assert held._owner_halted(root, BLOCKER) is True


def test_a_stage_with_no_activity_stamp_uses_its_mtime(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _setup(root, _halted(), None)
    assert held._owner_halted(root, BLOCKER) is False


def test_with_no_terminal_marker_the_owner_hold_is_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _setup(root, {"status": "resumed", "sizing_rel": replay.OBSERVED_HALT["sizing_rel"]}, BEFORE)
    assert held.owner_outlives_marker(root, replay.RUN_ID) is True


def test_recovery_obstruction_uses_the_same_owner_gate(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _setup(root, _halted(), BEFORE)
    quiet = drain.recovery_obstruction(root, replay.RUN_ID, replay.SIZING, successor="other-run")
    assert quiet != ("owner", replay.RUN_ID)
    _stage(root, AFTER)
    resumed = drain.recovery_obstruction(root, replay.RUN_ID, replay.SIZING, successor="other-run")
    assert resumed == ("owner", replay.RUN_ID)
