"""The cold-index benchmark's staged lookup opens no halted.json, a killed rebuild resumes, and its exit code follows the bars."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks import stage_cold_halted_index_budget as bench
from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx


@pytest.fixture(autouse=True)
def _default_horizon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(idx, "_stale_after_days_raw", lambda: None)


def test_staged_lookup_opens_no_marker_and_a_killed_rebuild_resumes(tmp_path: Path) -> None:
    row = bench.measure(tmp_path, 600, 2)
    assert row["marker_reads"] == 0 and row["sentinel_written"] is False and row["index_cold"] is True
    assert row["stage_ms"] < bench.BAR_MS
    assert row["full_reads"] == 600
    assert row["resume_reads_after_kill"] < row["full_reads"]
    assert row["resumed_complete"] is True


def test_the_legacy_scan_opens_every_run_dirs_marker(tmp_path: Path) -> None:
    row = bench.measure(tmp_path, 120, 2, legacy_scan=True)
    assert row["legacy_scan"] is True and row["marker_reads"] == 120


def test_build_repo_marks_every_nth_run_halted_and_returns_ten_live_keys(tmp_path: Path) -> None:
    keys = bench.build_repo(tmp_path, 100, 5)
    halted = list((tmp_path / "state" / "warp").glob("*/halted.json"))
    assert len(halted) == 20 and len(keys) == bench.CAPTURE_PATHS
    assert all((tmp_path / k).is_file() for k in keys)
    assert set(json.loads(halted[0].read_text(encoding="utf-8"))["run_artifacts"]["withheld"]) <= {
        f"pkg/w_{i}.py" for i in range(0, 100, 5)
    }


def test_main_keep_builds_a_cold_fixture_and_assert_gates_the_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core import temp_layout

    monkeypatch.setattr(bench, "declare_benchmark_origin", lambda: None)
    monkeypatch.setattr(temp_layout, "scratch_root", lambda repo_root=None: tmp_path)
    assert bench.main(["--run-dirs", "30", "--withheld-every", "3", "--keep"]) == 0
    kept = Path(json.loads(capsys.readouterr().out)["repo"])
    assert len(list((kept / "state" / "warp").iterdir())) == 30
    assert not (kept / idx.INDEX_DIR / idx.SENTINEL).exists()
    assert bench.main(["--run-dirs", "60", "--withheld-every", "2", "--assert"]) == 0
    monkeypatch.setattr(bench, "BAR_MS", -1.0)
    assert bench.main(["--run-dirs", "60", "--withheld-every", "2", "--assert"]) == 1
