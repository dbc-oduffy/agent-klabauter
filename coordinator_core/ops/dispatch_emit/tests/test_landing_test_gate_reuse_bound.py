"""Regression bound: a landing whose credited review leg tested the tree spawns no pytest and stays well inside the land budget."""

from __future__ import annotations

import os
import shutil
import stat

from coordinator_core.benchmarks import fixture_settings_home, landing_test_gate_reuse as bench
from coordinator_core.temp_layout import mkdtemp_in

PROCESS_TIME_BOUND_S = 0.5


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


def test_halted_naming_matches_the_per_run_scan_over_a_large_index(tmp_path, monkeypatch):
    import time

    from coordinator_core.ops.dispatch_emit import co_tenant_owner as cto
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for i in range(1500):
        idx.add_run(tmp_path, f"ask-20261101T000000-{i:06x}", [f"other/d{i}/f.py"], declared=[f"other/d{i}/f.py", "docs/x.md"])
    idx.add_run(tmp_path, "ask-20261102T000000-aaaaaa", ["pkg/a/b.py"], declared=["pkg/a/b.py"])
    idx.add_run(tmp_path, "ask-20261102T000000-bbbbbb", ["pkg/a"], declared=["pkg/a"])
    idx.add_run(tmp_path, "ask-20261102T000000-cccccc", ["pkg/other.py"], declared=["pkg/other.py"])
    state = cto._PeerState(tmp_path, "ask-x")
    expected_scan = {
        "pkg/a/b.py": {"ask-20261102T000000-aaaaaa", "ask-20261102T000000-bbbbbb"},
        "pkg/a": {"ask-20261102T000000-aaaaaa", "ask-20261102T000000-bbbbbb"},
        "pkg": {"ask-20261102T000000-aaaaaa", "ask-20261102T000000-bbbbbb", "ask-20261102T000000-cccccc"},
        "pkg/zzz.py": set(),
    }
    start = time.process_time()
    for path, want in expected_scan.items():
        up = tuple(cto.live_run_writes._ancestors_s(path))
        got = {rid for rid, _ in state.halted_naming(path, up)}
        by_scan = {
            rid for rid, entry in state._halted_entries.items()
            if cto._PathSet((*entry.paths, *entry.declared)).names(path, up)
        }
        assert got == by_scan == want, path
    assert time.process_time() - start < 0.5
