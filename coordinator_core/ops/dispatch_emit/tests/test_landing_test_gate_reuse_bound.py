"""Regression bound: a landing whose credited review leg tested the tree spawns no pytest and stays well inside the land budget."""

from __future__ import annotations

import os
import shutil
import stat

from coordinator_core.benchmarks import fixture_settings_home, landing_test_gate_reuse as bench
from coordinator_core.temp_layout import mkdtemp_in

PROCESS_TIME_BOUND_S = 3.0


def _make_writable_and_retry(func, path, _exc_info):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _measure(mutate_after_review: bool):
    work = mkdtemp_in("landing-gate-reuse-bound-", None)
    root = work / "repo"
    root.mkdir()
    try:
        with fixture_settings_home(work):
            landed = bench.build_fixture(root)
            if mutate_after_review:
                bench._write(root, bench.PRODUCT, "VALUE = 3\n")
            return bench.measure(root, landed)
    finally:
        shutil.rmtree(work, onerror=_make_writable_and_retry)


def test_hit_spawns_no_pytest_and_stays_under_the_bound():
    result = _measure(mutate_after_review=False)
    assert result["check"] == "pass", result
    assert result["findings"] == [], result
    assert result["pytest_spawns"] == 0, result
    assert result["child_spawns"] == 0, result
    assert result["process_time_s"] < PROCESS_TIME_BOUND_S, result


def test_a_blob_changed_since_review_still_spawns_the_retest():
    result = _measure(mutate_after_review=True)
    assert result["pytest_spawns"] == 1, result
