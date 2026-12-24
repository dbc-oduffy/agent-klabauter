"""The warm Bash call's file, process and chain-build counts are observed, and held to their recorded baseline.

Counts only, never wall time or CPU: the CPU bar is the benchmark's exit code (`exit_code`), not a test timing.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.benchmarks import bash_guard_call_cost as probe

#: Ceilings for one warm `git status --short -- AGENTS.md` call over `TOKEN_POPULATION` expired tokens.
#: `os_stats` carries pytest's own stats.
BASELINE = {
    "opens": 5,
    "listings": 5,
    "os_stats": 160,
    "dir_entry_stats": 0,
    "chain_builds": 1,
    "python_children": 0,
}


@pytest.fixture(scope="module")
def report():
    return probe.measure(counts_only=True)


def test_the_fixture_holds_a_population_of_expired_tokens(tmp_path: Path) -> None:
    from coordinator_core.benchmarks import fixture_settings_home
    from coordinator_core.ops.dispatch_emit import run_token

    with fixture_settings_home(tmp_path):
        root = tmp_path / "repo"
        root.mkdir()
        fx = probe.build_probe_fixture(root, 40)
        records = [r for _stem, r in run_token._cached_records(fx["token_dir"])]
    assert len(records) == 40
    assert not any(run_token._fresh(r) for r in records)


def test_a_call_over_the_default_population_reports_every_count(report) -> None:
    assert report["tokens"] == probe.TOKEN_POPULATION
    for key in ("opens", "stats", "listings", "chain_builds", "python_children", "os_stats", "dir_entry_stats"):
        assert isinstance(report[key], int) and report[key] >= 0, key
    assert report["stats"] == report["os_stats"] + report["dir_entry_stats"]


@pytest.mark.parametrize("key", sorted(BASELINE))
def test_a_count_stays_at_or_below_its_baseline(report, key: str) -> None:
    assert report[key] <= BASELINE[key], (key, report[key], BASELINE[key])


def test_dir_entry_stats_are_counted_through_a_wrapped_scandir(tmp_path: Path) -> None:
    for i in range(7):
        (tmp_path / f"f{i}.json").write_text("{}", encoding="utf-8")

    def scan() -> None:
        with os.scandir(tmp_path) as it:
            for entry in it:
                entry.stat()

    scandir_before = os.scandir
    counts = probe.count_call(scan)
    assert counts["dir_entry_stats"] == 7
    assert counts["os_stats"] == 0
    assert counts["listings"] == 1
    assert counts["stats"] == 7
    assert os.scandir is scandir_before


def test_os_stat_and_lstat_and_opens_are_counted(tmp_path: Path) -> None:
    target = tmp_path / "x.txt"
    target.write_text("x", encoding="utf-8")

    def touch() -> None:
        os.stat(target)
        os.lstat(target)
        target.stat()
        target.read_text(encoding="utf-8")

    counts = probe.count_call(touch)
    assert counts["os_stats"] >= 3
    assert counts["opens"] >= 1
    stat_before = os.stat
    probe.count_call(touch)
    assert os.stat is stat_before


def test_a_python_child_is_counted_and_a_foreign_start_is_not() -> None:
    def spawn_python() -> None:
        subprocess.run([sys.executable, "-c", "pass"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def foreign_start() -> None:
        sys.audit("subprocess.Popen", "git", ["git", "--version"], None, None)

    spawned = probe.count_call(spawn_python)
    assert spawned["python_children"] == 1
    assert spawned["process_starts"] == 1
    foreign = probe.count_call(foreign_start)
    assert foreign["process_starts"] == 1
    assert foreign["python_children"] == 0


def test_a_chain_build_is_counted_and_the_builder_restored() -> None:
    from coordinator_core.bash_guards import dispatch

    real = dispatch._build_guard_chain
    seen = []

    def build_twice() -> None:
        seen.append(dispatch._build_guard_chain is not real)
        for _ in range(2):
            try:
                dispatch._build_guard_chain("ls", "s", os.getcwd(), {}, None, False, None, prune=True)
            except Exception:
                pass

    counts = probe.count_call(build_twice)
    assert seen == [True]
    assert counts["chain_builds"] == 2
    assert dispatch._build_guard_chain is real


@pytest.mark.parametrize(
    ("cpu_ms", "expected"),
    [(None, 0), (9.9, 0), (probe.CPU_BAR_MS, 0), (10.1, 1), (22.0, 1)],
)
def test_the_exit_code_is_one_only_above_the_cpu_bar(cpu_ms, expected: int) -> None:
    assert probe.exit_code({"cpu_ms": cpu_ms}) == expected


def test_the_production_entry_prints_every_count_and_exits_zero_without_a_timing(capsys, monkeypatch) -> None:
    from coordinator_core.telemetry import op_latency

    monkeypatch.setenv(op_latency.ORIGIN_ENV, op_latency.BENCHMARK)
    code = probe.main(["--counts-only"])
    out = capsys.readouterr().out
    assert code == 0
    for key in ("cpu_ms=", "opens=", "stats=", "listings=", "chain_builds=", "python_children="):
        assert key in out, key
