"""The relay's Windows CPU reading is a 5-10 s rolling mean, never a 100 ms spike."""
import importlib.util
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


@pytest.fixture
def relay(monkeypatch):
    spec = importlib.util.spec_from_file_location("unimatrix_relay_cpu_window", BIN / "unimatrix-relay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_win_last", {"at": 0.0, "value": None})
    return mod


class _Box:
    """Fake clock plus GetSystemTimes whose busy fraction is a function of time."""

    def __init__(self, busy_at):
        self.t = 1000.0
        self.idle = 0
        self.total = 0
        self.busy_at = busy_at
        self.last = self.t
        self.naps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.naps.append(seconds)
        self.t += seconds

    def cpu_times(self):
        dt = self.t - self.last
        self.last = self.t
        ticks = int(dt * 1_000_000)
        self.total += ticks
        self.idle += int(ticks * (1 - self.busy_at(self.t)))
        return self.idle, self.total


def _load(relay, box, **kw):
    return relay._win_load(cpu_times=box.cpu_times, proc_times=lambda: {}, sleep=box.sleep, now=box.now, **kw)


def test_cold_reading_spans_the_minimum_window_and_carries_its_provenance(relay):
    box = _Box(lambda t: 0.5)
    box.cpu_times()
    reading = _load(relay, box)["cpu_reading"]
    assert relay._WIN_WINDOW_MIN_S <= reading["window_s"] <= relay._WIN_WINDOW_MAX_S
    assert reading["cpu_pct"] == pytest.approx(50.0, abs=0.1)
    assert reading["method"] == relay._WIN_CPU_METHOD
    assert reading["denominator"] == (relay.os.cpu_count() or 1)
    assert reading["sampled_at"]


def test_one_100ms_spike_inside_the_window_does_not_set_the_reading(relay):
    start = 1000.0
    box = _Box(lambda t: 1.0 if start + 2.0 <= t < start + 2.1 else 0.2)
    box.cpu_times()
    value = _load(relay, box)
    assert value["cpu_pct"] < 30.0
    assert value["cpu_reading"]["window_s"] >= relay._WIN_WINDOW_MIN_S


def test_warm_ring_is_read_without_waiting_and_stays_inside_the_max_window(relay):
    box = _Box(lambda t: 0.4)
    box.cpu_times()
    _load(relay, box)
    box.t += relay._WIN_SAMPLE_REUSE_S + 1.0
    box.naps.clear()
    value = _load(relay, box)
    assert box.naps == [relay._WIN_SAMPLE_GAP_S]
    assert relay._WIN_WINDOW_MIN_S <= value["cpu_reading"]["window_s"] <= relay._WIN_WINDOW_MAX_S


def test_a_stale_ring_is_dropped_so_the_window_never_exceeds_the_maximum(relay):
    box = _Box(lambda t: 0.6)
    box.cpu_times()
    _load(relay, box)
    box.t += 60.0
    reading = _load(relay, box)["cpu_reading"]
    assert reading["window_s"] <= relay._WIN_WINDOW_MAX_S
    assert reading["cpu_pct"] == pytest.approx(60.0, abs=0.5)


def test_thresholds_and_reuse_are_unchanged(relay):
    assert relay._WIN_SAMPLE_GAP_S == 0.1 and relay._WIN_SAMPLE_REUSE_S == 5.0
