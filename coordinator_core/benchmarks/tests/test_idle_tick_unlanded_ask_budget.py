"""The idle-tick benchmark measures a real tick over seeded asks and its exit code follows the budget."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import benchmarks
from coordinator_core.benchmarks import idle_tick_unlanded_ask_budget as bench
from coordinator_core.ops.dispatch_emit import unlanded_ask

SMALL = unlanded_ask.SCAN_BUDGET + 6


def test_defaults_are_two_hundred_asks_under_two_hundred_ms() -> None:
    assert bench.ASKS == 200
    assert bench.BUDGET_MS == 200.0


def test_fixture_seeds_sizing_less_halted_and_quiet_asks(tmp_path: Path) -> None:
    run_ids = bench.build_fixture(tmp_path / "repo", 1_000_000.0, 10)

    assert len(run_ids) == 10
    halted = [r for r in run_ids if (tmp_path / "repo" / "state" / "warp" / r / "halted.json").is_file()]
    assert len(halted) == 5
    stage = json.loads((tmp_path / "repo" / "state" / "warp" / run_ids[1] / "run-stage.json").read_text())
    assert stage["stage"] == "executor" and stage["session_id"]
    assert not list((tmp_path / "repo").rglob("run.json"))


def test_measured_tick_notices_every_ask_and_bills_each_snapshot_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.warm import recovery_roots

    monkeypatch.setattr(recovery_roots, "eligible", lambda root, registered: True)
    row = bench.measure(tmp_path, SMALL)

    assert row.notices == SMALL
    assert row.snapshot_builds >= 1
    assert row.tick_process_ms >= row.snapshot_builds * bench.SNAPSHOT_COST_MS * 0.9
    assert row.spawns == 0


@pytest.mark.parametrize(("tick_ms", "expected"), [(bench.BUDGET_MS - 1.0, 0), (bench.BUDGET_MS + 1.0, 1)])
def test_exit_code_follows_the_budget(monkeypatch: pytest.MonkeyPatch, tick_ms: float, expected: int) -> None:
    monkeypatch.setattr(benchmarks, "declare_benchmark_origin", lambda: None)
    monkeypatch.setattr(bench, "run_benchmark", lambda *a, **k: bench.Row(tick_ms, 1, 0, 0, bench.ASKS))

    assert bench.main() == expected
