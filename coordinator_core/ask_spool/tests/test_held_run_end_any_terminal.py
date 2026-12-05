"""A held ask behind a run_end blocker fires on the first idle tick after the blocker run reaches any terminal state."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, held
from coordinator_core.benchmarks import held_run_end_replay as replay


@pytest.fixture(autouse=True)
def _settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


@pytest.mark.parametrize("case", sorted(replay.CASES))
def test_a_held_ask_fires_on_the_first_tick_after_its_blocker_run_ends(tmp_path: Path, case: str) -> None:
    result = replay.run_case(case, tmp_path / "repo")
    assert result["fired_ticks"] == 1, result["stage"]


def test_the_observed_halt_marker_releases_the_held_entry(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    replay._write_text(root / replay.SIZING, "schema: sizing-object\nname: r\nintent: r\n")
    spool_id = replay._hold(root)
    run_dir = root / "state" / "warp" / replay.RUN_ID
    replay._write(run_dir / "run.json", {})
    replay._write(run_dir / "halted.json", replay.OBSERVED_HALT)
    header = {**dict(held.held_entries(root))[spool_id], "spool_id": spool_id}
    assert held.evaluate(root, header) == held.READY


def test_a_resumed_blocker_run_keeps_the_entry_held_and_never_kicks(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    replay._write_text(root / replay.SIZING, "schema: sizing-object\nname: r\nintent: r\n")
    replay._hold(root)
    run_dir = root / "state" / "warp" / replay.RUN_ID
    replay._write(run_dir / "run.json", {})
    replay._write(run_dir / "halted.json", {**replay.OBSERVED_HALT, "status": "resumed"})
    kicked: list = []
    assert drain.held_tick([root], kicked.append) is True
    assert kicked == []
