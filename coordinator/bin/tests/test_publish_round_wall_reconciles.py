"""A publish round's wall is attributed to named phases that sum to it within 1%.

The phase clock is contiguous (each phase opens where the last closed), so the printed spans reconcile
with round wall; the summary prints the unattributed remainder and a FAIL line past the 1% bar; every
phase the plan names is wired to a production symbol (`_main` and `_run_round` open the switched ones). Stub-only: a fake clock, no git, no subprocess.

Run: python -m pytest coordinator/bin/tests/test_publish_round_wall_reconciles.py -q
"""

from __future__ import annotations

import importlib.util
import inspect
import io
import re
import sys
import time as _real_time
from pathlib import Path

import pytest

_BIN_DIR = Path(__file__).resolve().parent.parent
_LIB_DIR = _BIN_DIR.parent / "lib"
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _BIN_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load("publish_round_wall_reconciles_under_test", "publish.py")

#: The plan's named phases, each with where it is wired in production: a decorated function, or a
#: `_round_clock_switch` call in `main` / `_run_round`.
_DECORATED = {
    "round_mirror_clone": "_clone_round_mirrors",
    "per_row_anchoring": "_anchor_toplevel_and_prefix",
    "source_materialize": "_git_materialize_ref",
    "per_row_source_sha_pin": "_round_pin_source_sha",
    "round_planning": "_plan_round_for_root",
    "pre_sync_gates": "run_pre_sync_gates",
    "door_rebuild": "emit_door_name_map_for_publish_row",
    "identity_check": "dispatch_end_of_run_identity_check",
    "teardown": "_cleanup_shadow_roots",
}
_SWITCHED = {
    "lease_and_dest_refresh": "_main",
    "row_staging": "_run_round",
    "end_of_run_gates": "_run_round",
    "round_landing": "_run_round",
}
_BASE_PHASE = "startup_target_resolve"


class _FakeTime:
    """`time` with a hand-advanced perf_counter/process_time; every other attribute is the real one."""

    def __init__(self) -> None:
        self.now = 1000.0

    def perf_counter(self) -> float:
        return self.now

    def process_time(self) -> float:
        return self.now - 1000.0

    def __getattr__(self, name: str):
        return getattr(_real_time, name)


@pytest.fixture
def fake_time(monkeypatch) -> _FakeTime:
    fake = _FakeTime()
    monkeypatch.setattr(publish, "time", fake)
    monkeypatch.setattr(publish, "_ROUND_CLOCK", None)
    return fake


_PHASE_LINE = re.compile(r"^  \[timing\]   <round>: phase:(?P<name>[a-z_]+): (?P<wall>\d+\.\d{3})s wall /")
_WALL_LINE = re.compile(r"^  \[timing\] round wall time: (?P<wall>\d+\.\d{3})s; attributed: (?P<att>-?\d+\.\d{3})s; unattributed: (?P<un>-?\d+\.\d{3})s$")


def _summary(fake: _FakeTime, start: float) -> "list[str]":
    out = io.StringIO()
    publish._print_round_timing_summary([], start, out=out)
    return out.getvalue().splitlines()


def _run_stub_round(fake: _FakeTime, *, unclassified_s: float) -> "list[str]":
    start = fake.now
    publish._round_clock_start(start)
    fake.now += 16.0
    with publish._round_phase("round_mirror_clone"):
        fake.now += 32.1
    publish._round_clock_switch("row_staging")
    with publish._round_phase("per_row_anchoring"):
        fake.now += 5.0
    with publish._round_phase("source_materialize"):
        fake.now += 3.0
        with publish._round_phase("per_row_source_sha_pin"):
            fake.now += 2.0
    with publish._round_phase("pre_sync_gates"):
        fake.now += 7.0
    with publish._round_phase("door_rebuild"):
        fake.now += 9.0
    publish._round_clock_switch("lease_and_dest_refresh")
    fake.now += 8.0
    with publish._round_phase("round_planning"):
        fake.now += 4.0
    publish._round_clock_switch("end_of_run_gates")
    fake.now += 20.0
    with publish._round_phase("identity_check"):
        fake.now += 12.0
    publish._round_clock_switch("round_landing")
    fake.now += 6.0
    publish._round_clock_switch("teardown")
    fake.now += 9.0
    publish._round_clock_switch(publish._ROUND_UNCLASSIFIED)
    fake.now += unclassified_s
    return _summary(fake, start)


def test_phase_spans_sum_to_round_wall_within_one_percent(fake_time):
    lines = _run_stub_round(fake_time, unclassified_s=0.2)

    spans = {m["name"]: float(m["wall"]) for m in map(_PHASE_LINE.match, lines) if m}
    wall = next(float(m["wall"]) for m in map(_WALL_LINE.match, lines) if m)
    assert abs(wall - sum(spans.values())) <= 0.01 * wall
    assert not any("FAIL" in line for line in lines)
    for phase in [_BASE_PHASE, *_DECORATED, *_SWITCHED]:
        assert phase in spans, phase
    assert spans["source_materialize"] == pytest.approx(3.0)
    assert spans["per_row_source_sha_pin"] == pytest.approx(2.0)


def test_unattributed_remainder_over_the_bar_prints_fail(fake_time):
    lines = _run_stub_round(fake_time, unclassified_s=25.0)

    wall_line = next(m for m in map(_WALL_LINE.match, lines) if m)
    assert float(wall_line["un"]) == pytest.approx(25.0)
    fail = [line for line in lines if "FAIL" in line]
    assert len(fail) == 1 and "unattributed 25.000s" in fail[0]


def test_unattributed_remainder_at_the_bar_passes(fake_time):
    start = fake_time.now
    publish._round_clock_start(start)
    fake_time.now += 99.0
    publish._round_clock_switch(publish._ROUND_UNCLASSIFIED)
    fake_time.now += 1.0

    lines = _summary(fake_time, start)

    assert not any("FAIL" in line for line in lines)
    publish._round_clock_switch("teardown")
    fake_time.now += 0.1
    lines = _summary(fake_time, start)
    assert not any("FAIL" in line for line in lines)


def test_nested_phase_hands_its_time_back_to_the_enclosing_phase(fake_time):
    publish._round_clock_start(fake_time.now)
    publish._round_clock_switch("row_staging")
    fake_time.now += 1.0
    with publish._round_phase("source_materialize"):
        fake_time.now += 2.0
    fake_time.now += 4.0

    spans = {name: wall for name, wall, _cpu in publish._ROUND_CLOCK.spans(fake_time.now)}

    assert spans["row_staging"] == pytest.approx(5.0)
    assert spans["source_materialize"] == pytest.approx(2.0)
    assert sum(spans.values()) == pytest.approx(7.0)


def test_a_phase_scope_outside_a_round_is_a_no_op(monkeypatch):
    monkeypatch.setattr(publish, "_ROUND_CLOCK", None)
    with publish._round_phase("teardown"):
        pass
    publish._round_clock_switch("teardown")
    assert publish._ROUND_CLOCK is None


@pytest.mark.parametrize("phase,symbol", sorted(_DECORATED.items()))
def test_each_decorated_symbol_carries_its_named_phase(phase, symbol):
    assert getattr(getattr(publish, symbol), "round_phase", None) == phase


@pytest.mark.parametrize("phase,owner", sorted(_SWITCHED.items()))
def test_each_switched_phase_is_opened_by_its_driver(phase, owner):
    assert f'_round_clock_switch("{phase}")' in inspect.getsource(getattr(publish, owner))


def test_main_installs_the_clock_at_the_round_wall_start():
    source = inspect.getsource(publish._main)
    assert source.index("_round_wall_start = time.perf_counter()") < source.index("_round_clock_start(_round_wall_start)")


def test_percolate_round_prints_fail_when_driver_remainder_exceeds_one_percent():
    pr = _load("percolate_round_wall_reconciles_under_test", "percolate-round.py")

    assert pr.unattributed_wall_fail_line("alpha", 100.0, 99.5) is None
    assert pr.unattributed_wall_fail_line("alpha", 100.0, 99.0) is None
    line = pr.unattributed_wall_fail_line("alpha", 100.0, 98.0)
    assert line is not None and "FAIL" in line and "2.000s" in line
    assert pr.unattributed_wall_fail_line("alpha", 0.0, 0.0) is None
