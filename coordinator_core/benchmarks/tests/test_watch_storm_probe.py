"""`watch_storm_probe`: thresholds, exit codes and output fields, with the load and sampler stubbed."""

from __future__ import annotations

import subprocess
import time

import pytest

from coordinator_core.benchmarks import watch_storm_probe as probe

_FIELDS = ("known_starts=", "seen_starts=", "seen_ratio=", "probe_cpu_s=", "avg_core=", "spawns=")
_OK = {"known_starts": 10, "seen_starts": 8, "seen_ratio": 0.8, "probe_cpu_s": 0.3, "avg_core": 0.005, "spawns": 0}


@pytest.fixture(autouse=True)
def _as_windows(monkeypatch):
    monkeypatch.setattr(probe, "_IS_WINDOWS", True)
    monkeypatch.setattr(probe, "declare_benchmark_origin", lambda: None)


def _stub(monkeypatch, *, started: int = 10, noticed: int = 10, cpu_s: float = 0.3, spawn: bool = False):
    """Stub the load and the sampler; `noticed` of `started` logged processes reach `seen`."""
    logged: list = []

    def start_load():
        return lambda: logged

    def sample(*, seen):
        now = time.time()
        logged.extend([100 + i, now, now] for i in range(started))
        seen.extend((100 + i, now) for i in range(noticed))
        if spawn:
            subprocess.Popen("stubbed")
        return {"window_s": 3.0, "probe_cpu_s": cpu_s}

    monkeypatch.setattr(probe, "_start_load", start_load)
    monkeypatch.setattr(probe.proc_storm, "sample", sample)


def test_passing_run_prints_every_field_and_exits_0(monkeypatch, capsys):
    _stub(monkeypatch, noticed=8)
    assert probe.main([]) == 0
    out = capsys.readouterr().out
    assert all(field in out for field in _FIELDS)
    assert "known_starts=10 seen_starts=8 seen_ratio=0.800" in out
    assert "spawns=0" in out


@pytest.mark.parametrize(
    "kwargs,name",
    [({"noticed": 7}, "seen_ratio"), ({"started": 0, "noticed": 0}, "seen_ratio"), ({"cpu_s": 0.5}, "probe_cpu_s")],
)
def test_failed_threshold_still_prints_numbers_and_exits_1(monkeypatch, capsys, kwargs, name):
    _stub(monkeypatch, **kwargs)
    assert probe.main([]) == 1
    captured = capsys.readouterr()
    assert all(field in captured.out for field in _FIELDS)
    assert name in captured.err


def test_a_launch_during_the_sample_is_counted(monkeypatch, capsys):
    class _NoPopen:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(subprocess, "Popen", _NoPopen)
    _stub(monkeypatch, spawn=True)
    assert probe.main([]) == 1
    assert "spawns=1" in capsys.readouterr().out


@pytest.mark.parametrize(
    "field,value",
    [("seen_ratio", 0.799), ("probe_cpu_s", 0.5), ("avg_core", 0.1), ("spawns", 1)],
)
def test_each_threshold_bounds_both_sides(field, value):
    assert probe.failed_thresholds(_OK) == []
    assert probe.failed_thresholds({**_OK, field: value}) == [field]


def test_sampler_without_a_result_exits_1(monkeypatch, capsys):
    monkeypatch.setattr(probe, "_start_load", lambda: lambda: [])
    monkeypatch.setattr(probe.proc_storm, "sample", lambda *, seen: None)
    assert probe.main([]) == 1
    assert "returned None" in capsys.readouterr().err


def test_match_needs_both_pid_and_create_time_inside_the_window():
    starts = [[1, 10.0, 10.01], [2, 11.0, 11.01], [3, 99.0, 99.01]]
    seen = [(1, 10.005), (2, 4.0), (3, 99.005), (7, 11.0)]
    assert probe._count_seen(starts, seen, 9.0, 13.0) == (2, 1)


@pytest.mark.parametrize("argv", [[], ["--load-seconds", "1"]])
def test_off_windows_exits_3_with_one_line(monkeypatch, capsys, argv):
    monkeypatch.setattr(probe, "_IS_WINDOWS", False)
    assert probe.main(argv) == 3
    assert len(capsys.readouterr().err.strip().splitlines()) == 1


def test_load_mode_runs_only_the_load(monkeypatch):
    calls: list = []
    monkeypatch.setattr(probe.box_load, "core_count", lambda: 8)
    monkeypatch.setattr(probe, "_generate_load", lambda workers, stop, deadline: calls.append(workers))
    monkeypatch.setattr(probe, "measure", lambda: pytest.fail("measured in load mode"))
    assert probe.main(["--load-seconds", "1"]) == 0
    assert calls == [10]


def test_load_kills_live_children_on_interrupt(monkeypatch):
    killed: list = []

    class _Child:
        pid = 1

        def __init__(self, *args, **kwargs):
            self.dead = probe.threading.Event()

        def wait(self):
            self.dead.wait(5)

        def kill(self):
            killed.append(self)
            self.dead.set()

    class _Interrupted(type(probe.threading.Event())):
        def wait(self, timeout=None):
            time.sleep(0.05)
            raise KeyboardInterrupt

    monkeypatch.setattr(probe.subprocess, "Popen", _Child)
    with pytest.raises(KeyboardInterrupt):
        probe._generate_load(2, _Interrupted(), time.monotonic() + 5)
    assert len(killed) == 2
