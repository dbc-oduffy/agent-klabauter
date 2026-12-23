"""
coordinator_core.telemetry.tests.test_host_sampler_read_load -- coverage for
coordinator_core.telemetry.host_sampler.read_load, the public read-only load
reader added for workflow admission (docs/plans/2026-09-27-load-aware-
workflow-admission.md C1).

Purpose: pins read_load()'s shape, the unclamped POSIX cpu_load arithmetic,
the Windows busy-fraction arithmetic (both the held-snapshot fast path and
the fresh-pair fallback), the never-raises/never-writes/never-spawns
contract, and the in-process cost ratchet.

Spec backlink: docs/plans/2026-09-27-load-aware-workflow-admission.md § C1
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.telemetry import host_sampler


def test_read_load_shape() -> None:
    row = host_sampler.read_load()
    for field in ("cpu_load", "mem_avail_mb", "mem_total_mb", "platform", "read_cost_ms"):
        assert field in row
    assert row["platform"] in ("linux", "darwin", "windows", "other")
    assert isinstance(row["read_cost_ms"], float)


def test_read_load_never_writes_sink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_HOST_SAMPLER_SINK_OVERRIDE", str(tmp_path / "should-not-appear.jsonl"))
    host_sampler.read_load()
    for _root, _dirs, files in os.walk(tmp_path):
        assert "should-not-appear.jsonl" not in files
    assert not hub_for_common(tmp_path / ".git").exists()


def test_read_load_spawns_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        raise AssertionError("read_load must never spawn a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    row = host_sampler.read_load()
    assert row is not None


def test_posix_cpu_load_unclamped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "getloadavg", lambda: (8.0, 8.0, 8.0), raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    assert host_sampler._posix_cpu_load() == pytest.approx(2.0)


def test_posix_cpu_load_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom():
        raise OSError("no loadavg here")

    monkeypatch.setattr(os, "getloadavg", _boom, raising=False)
    assert host_sampler._posix_cpu_load() is None


def test_windows_cpu_pct_arithmetic_bounds() -> None:
    # Exercise the pure delta arithmetic directly -- no ctypes required, runs
    # on every host.
    first = (0, 1000, 500)
    second = (100, 3000, 1500)
    pct = host_sampler._cpu_pct_from_snapshots(first, second)
    assert pct is not None
    assert 0.0 <= pct <= 100.0


def test_windows_cpu_load_busy_fraction_in_unit_range(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_sampler, "_windows_load_snapshots", [])
    readings = iter([(0, 1000, 500), (100, 3000, 1500)])

    def _fake_snapshot():
        return next(readings)

    fraction, _window = host_sampler._windows_cpu_load(
        snapshot_fn=_fake_snapshot, sleep=lambda _s: None, monotonic=lambda: 1.0
    )
    assert fraction is not None
    assert 0.0 <= fraction <= 1.0


def test_windows_cpu_load_held_snapshot_skips_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    # Seed a held snapshot 1s old (within [0.25, 60]s) so the fast path
    # fires and no sleep is ever called.
    monkeypatch.setattr(
        host_sampler, "_windows_load_snapshots", [(0.0, (0, 1000, 500))]
    )

    def _fake_snapshot():
        return (100, 3000, 1500)

    def _boom_sleep(_s):
        raise AssertionError("held-snapshot path must not sleep")

    fraction, _window = host_sampler._windows_cpu_load(
        snapshot_fn=_fake_snapshot, sleep=_boom_sleep, monotonic=lambda: 1.0
    )
    assert fraction is not None
    assert 0.0 <= fraction <= 1.0


def test_windows_cpu_load_stale_snapshot_falls_back_with_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    # Held snapshot 120s old -- outside the [0.25, 60]s window, so the
    # fresh-pair fallback runs and DOES sleep once.
    monkeypatch.setattr(
        host_sampler, "_windows_load_snapshots", [(0.0, (0, 1000, 500))]
    )
    readings = iter([(0, 2000, 1000), (100, 4000, 2000)])
    sleep_calls = []

    def _fake_snapshot():
        return next(readings)

    def _record_sleep(s):
        sleep_calls.append(s)

    fraction, _window = host_sampler._windows_cpu_load(
        snapshot_fn=_fake_snapshot, sleep=_record_sleep, monotonic=lambda: 200.0
    )
    assert fraction is not None
    assert 0.0 <= fraction <= 1.0
    assert len(sleep_calls) == 1


class _Box:
    """Fake clock plus GetSystemTimes ticks, busy at `busy(t)`; advances in 10ms steps."""

    def __init__(self, busy) -> None:
        self.t, self.idle, self.kernel, self.busy, self.naps = 0.0, 0, 0, busy, []

    def advance(self, seconds: float) -> None:
        for _ in range(round(seconds * 100)):
            self.kernel += 1000
            self.idle += round(1000 * (1 - self.busy(self.t)))
            self.t += 0.01

    def sleep(self, seconds: float) -> None:
        self.naps.append(seconds)
        self.advance(seconds)

    def read(self) -> tuple:
        return host_sampler._windows_cpu_load(
            snapshot_fn=lambda: (self.idle, self.kernel, 0), sleep=self.sleep, monotonic=lambda: self.t
        )


def test_windows_cpu_load_averages_over_five_seconds_however_often_it_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_sampler, "_windows_load_snapshots", [])
    box = _Box(lambda t: 1.0 if 9.7 <= t < 10.0 else 0.2)
    box.read()
    while box.t < 9.99:
        box.advance(0.3)
        fraction, window = box.read()
    assert 5.0 <= window <= 10.0
    assert fraction < 0.3, "a 0.3s spike set the reading"
    assert box.naps == [host_sampler._WINDOWS_CPU_SAMPLE_GAP_SECS]
    assert len(host_sampler._windows_load_snapshots) <= 8


def test_windows_cpu_load_reports_its_short_window_while_the_process_is_young(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_sampler, "_windows_load_snapshots", [])
    box = _Box(lambda _t: 0.5)
    assert box.read() == (pytest.approx(0.5), host_sampler._WINDOWS_CPU_SAMPLE_GAP_SECS)
    box.advance(2.0)
    fraction, window = box.read()
    assert fraction == pytest.approx(0.5) and window == pytest.approx(2.05)


def test_read_load_names_how_the_cpu_figure_was_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    row = host_sampler.read_load()
    assert row["cpu_method"] and row["cpu_window_s"] > 0 and row["cpu_count"] >= 1 and row["sampled_at"] > 0
    monkeypatch.setattr(host_sampler, "_IS_WINDOWS", True)
    monkeypatch.setattr(host_sampler, "_windows_cpu_load", lambda: (0.4, 5.5))
    row = host_sampler.read_load()
    assert (row["cpu_load"], row["cpu_method"], row["cpu_window_s"]) == (0.4, "system_times_delta", 5.5)


def test_windows_cpu_load_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_sampler, "_windows_load_snapshots", [])

    def _boom():
        raise OSError("no GetSystemTimes here")

    assert host_sampler._windows_cpu_load(snapshot_fn=_boom) == (None, None)


def test_read_load_never_raises_when_every_primitive_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        raise RuntimeError("primitive failure")

    monkeypatch.setattr(host_sampler, "_posix_cpu_load", _boom)
    monkeypatch.setattr(host_sampler, "_posix_memory_mb", _boom)
    monkeypatch.setattr(host_sampler, "_darwin_memory_mb", _boom)
    monkeypatch.setattr(host_sampler, "_windows_cpu_load", _boom)
    monkeypatch.setattr(host_sampler, "_windows_memory_mb", _boom)

    row = host_sampler.read_load()
    assert row is not None
    assert row["cpu_load"] is None


def test_read_load_cost_under_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    # The ceiling gates the steady-state path (warm held snapshot). A cold
    # Windows call pays _WINDOWS_CPU_SAMPLE_GAP_SECS (== the ceiling) by design,
    # so seed an in-window snapshot instead of depending on test ordering.
    if host_sampler._IS_WINDOWS:
        seed = host_sampler._windows_get_system_times()
        monkeypatch.setattr(
            host_sampler, "_windows_load_snapshots", [(time.monotonic() - 1.0, seed)]
        )
    t0 = time.perf_counter()
    row = host_sampler.read_load()
    wall_ms = (time.perf_counter() - t0) * 1000.0
    assert row["read_cost_ms"] < host_sampler._MAX_READ_LOAD_COST_MS, (
        f"read_load() measured cost {row['read_cost_ms']:.2f}ms exceeds "
        f"ceiling {host_sampler._MAX_READ_LOAD_COST_MS}ms (wall {wall_ms:.2f}ms)"
    )
