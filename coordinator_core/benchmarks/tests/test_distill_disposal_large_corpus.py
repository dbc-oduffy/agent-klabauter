"""Tests for the distill disposal large-corpus bench: corpus shape and a small end-to-end run."""

from __future__ import annotations

import pytest

from coordinator_core.benchmarks import distill_disposal_large_corpus as bench
from pathlib import Path

# Spawns real git/python processes; runs at cadence gates, not per-commit.
pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_build_corpus_meets_requested_shape(tmp_path: Path) -> None:
    built = bench.build_corpus(tmp_path / "c", files=120, candidates=10, cited=3)
    assert len(built["eligible"]) == 10
    assert len(built["candidates"]) == 13
    n_files = sum(1 for p in (tmp_path / "c").rglob("*.md"))
    assert n_files >= 120


def test_default_scale_matches_issue_72() -> None:
    assert bench.DEFAULT_FILES >= 5000
    assert bench.DEFAULT_CANDIDATES >= 200


def test_run_reports_process_time_and_spawns_for_both_ops(tmp_path: Path) -> None:
    rows = bench.run(files=60, candidates=5, base_dir=tmp_path)
    assert [r["op"] for r in rows] == [
        "distill.assemble_disposal_manifest",
        "distill.apply_disposal",
    ]
    for r in rows:
        assert r["ok"], r
        assert r["process_ms"] > 0
        assert r["spawns"] >= 0
    applied = rows[1]
    assert applied["within_limit"] is True, applied
    assert applied["index_matches_head"] is True, applied
    assert applied["foreign_stage_kept"] is True, applied
    assert applied["cleanup_removed"] == len(bench.WARP_RUNS), applied


def test_index_state_reports_a_stale_index_and_a_committed_foreign_file(tmp_path: Path) -> None:
    root = tmp_path / "c"
    bench.build_corpus(root, files=20, candidates=2, cited=1)
    before = bench._git(root, "rev-parse", "HEAD")
    (root / bench.FOREIGN_STAGE).write_text("unrelated\n", encoding="utf-8")
    bench._git(root, "add", "--", bench.FOREIGN_STAGE)
    assert bench._index_state(root, before) == {"index_matches_head": None, "foreign_stage_kept": True}

    bench._git(root, "commit", "-q", "-m", "sweeps the foreign file")
    assert bench._index_state(root, before) == {"index_matches_head": True, "foreign_stage_kept": False}

    bench._git(root, "update-index", "--force-remove", bench.FOREIGN_STAGE)
    assert bench._index_state(root, before)["index_matches_head"] is False
