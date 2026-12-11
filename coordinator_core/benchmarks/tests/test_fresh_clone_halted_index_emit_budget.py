"""The fresh-clone halted-index emit benchmark reports its JSON shape and counts the fixture it builds."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.benchmarks import fresh_clone_halted_index_emit_budget as bench

KEYS = {"process_ms", "spawns", "index_files_created", "sentinel_written", "runs_with_withheld"}


def test_report_has_the_falsifier_keys_and_counts_withholding_runs(tmp_path: Path) -> None:
    report = bench.run_benchmark(base=tmp_path, run_dirs=40, withheld_every=5)
    assert KEYS <= set(report)
    assert report["run_dirs"] == 40
    assert report["runs_with_withheld"] == 8
    assert isinstance(report["process_ms"], float)
    assert isinstance(report["sentinel_written"], bool)
    assert report["spawns"] >= 0 and report["index_files_created"] >= 0


def test_migrate_flag_is_accepted_whether_or_not_the_module_has_migrate_compact(tmp_path: Path) -> None:
    report = bench.run_benchmark(base=tmp_path, run_dirs=20, withheld_every=5, migrate=True)
    assert KEYS <= set(report)
    assert report["runs_with_withheld"] == 4


def test_main_prints_one_json_line(capsys, monkeypatch) -> None:
    monkeypatch.setattr("coordinator_core.benchmarks.declare_benchmark_origin", lambda: None)
    assert bench.main(["--run-dirs", "20", "--withheld-every", "4"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert KEYS <= set(json.loads(lines[0]))


def test_count_repo_counts_runs_holding_withheld_keys(tmp_path: Path) -> None:
    bench.build_fixture(tmp_path, 30, 5)
    # 30 dirs; 6 withhold (i % 5 == 0); of the rest, i % 7 == 0 and i % 5 != 0 (7, 14, 21, 28) are superseded
    assert bench.count_repo(tmp_path) == {"run_dirs": 30, "halted_runs": 26, "runs_with_withheld": 6}


def test_count_repo_of_a_checkout_without_state_warp_is_zero(tmp_path: Path) -> None:
    assert bench.count_repo(tmp_path) == {"run_dirs": 0, "halted_runs": 0, "runs_with_withheld": 0}
