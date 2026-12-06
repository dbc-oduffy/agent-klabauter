"""Pins the fail-open loop's result line, window arithmetic and refusal paths; no live engine is driven."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from coordinator_core.benchmarks import warm_restart_fail_open_loop as loop
from coordinator_core.benchmarks.warm_restart_fail_open_loop import Call, ShimCall
from coordinator_core.warm import swap_window_report

LINE_RE = re.compile(
    r"^fail_open_rows=\d+ connect_ms_p100=(\d+\.\d|n/a) shim_dial_ms_p100=(\d+\.\d|n/a) "
    r"neutral_unknown=\d+ class_irreversible=\d+$"
)


@pytest.fixture(autouse=True)
def _scoped_origin_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_INVOCATION_ORIGIN", "benchmark")


def _call(index: int, start: float, wall_ms: float, fail_open: bool = False, irreversible: bool = False) -> Call:
    return Call(index, start, start + wall_ms / 1000.0, wall_ms, fail_open, irreversible)


def test_format_line_matches_the_pinned_shape() -> None:
    line = loop.format_line(3, 12.34, 8.0, 2, 1)
    assert line == "fail_open_rows=3 connect_ms_p100=12.3 shim_dial_ms_p100=8.0 neutral_unknown=2 class_irreversible=1"
    assert LINE_RE.match(line)
    assert LINE_RE.match(loop.format_line(0, None, None, 0, 0))


def test_connect_p100_starts_at_the_first_answered_call_after_the_stop() -> None:
    calls = [
        _call(9, 100.0, 900.0),
        _call(10, 101.0, 800.0),
        _call(11, 102.0, 505.0, fail_open=True),
        _call(12, 103.0, 20.0),
        _call(13, 104.0, 40.0),
        _call(14, 105.0, 30.0),
    ]
    assert loop.successor_index(calls, stop_after=10) == 3
    assert loop.connect_ms_p100(calls, stop_after=10) == 40.0


def test_connect_p100_is_none_when_no_call_answers_after_the_stop() -> None:
    calls = [_call(10, 100.0, 5.0), _call(11, 101.0, 505.0, fail_open=True)]
    assert loop.connect_ms_p100(calls, stop_after=10) is None


def test_shim_dial_p100_takes_the_max_timed_dial_from_the_successor_on() -> None:
    shim_calls = [ShimCall(500.0, False), ShimCall(None, True), ShimCall(12.0, False), ShimCall(30.0, False)]
    assert loop.shim_dial_ms_p100(shim_calls, 1) == 30.0
    assert loop.shim_dial_ms_p100(shim_calls, None) is None
    assert loop.shim_dial_ms_p100([ShimCall(None, True)], 0) is None


def test_window_bounds_span_the_loop() -> None:
    calls = [_call(1, 100.0, 1000.0), _call(2, 105.0, 500.0)]
    assert loop.window_bounds(calls) == (100.0, 105.5)
    assert loop.window_bounds([]) is None


def test_window_count_reads_only_rows_inside_the_loop_window(tmp_path: Path) -> None:
    log = tmp_path / "state" / "door-fail-open.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        "ts=1970-01-01T00:01:30Z cause=before the loop\n"
        "ts=1970-01-01T00:01:42Z cause=engine unreachable\n"
        "ts=1970-01-01T00:01:44Z cause=connection closed or read failed\n"
        "ts=1970-01-01T00:03:00Z cause=after the loop\n",
        encoding="utf-8",
    )
    calls = [_call(1, 100.0, 1000.0), _call(2, 104.0, 1500.0)]
    bounds = loop.window_bounds(calls)
    result = swap_window_report.count_fail_opens(tmp_path, bounds[0], bounds[1])
    assert result.status == swap_window_report.STATUS_COUNTED
    assert result.count == 2
    assert result.first_cause == "engine unreachable"


def test_is_fail_open_recognizes_the_door_envelopes_and_empty_output() -> None:
    assert loop.is_fail_open("")
    assert loop.is_fail_open("coordinator-door: guard not evaluated (engine unreachable)")
    assert loop.is_fail_open("guard did not run")
    assert not loop.is_fail_open('{"hookSpecificOutput":{"permissionDecision":"allow"}}')


def test_installed_door_is_found_under_the_settings_home_bin(tmp_path: Path) -> None:
    assert loop.installed_door(tmp_path) is None
    (tmp_path / "bin").mkdir()
    door = tmp_path / "bin" / "coordinator-invoke"
    door.write_text("", encoding="utf-8")
    assert loop.installed_door(tmp_path) == door


def test_measure_counts_rows_and_irreversible_calls_from_a_fake_door(tmp_path: Path, monkeypatch) -> None:
    log = tmp_path / "state" / "door-fail-open.log"
    log.parent.mkdir(parents=True)
    log.write_text("ts=2001-09-09T01:46:40Z cause=engine unreachable\n", encoding="utf-8")
    base = 1000000000.0

    def fake_door_call(door, cwd, index, command="ls"):
        return Call(index, base + index * 0.1, base + index * 0.1 + 0.05, 20.0 + index, index == 3, index == 4)

    monkeypatch.setattr(loop, "door_call", fake_door_call)
    monkeypatch.setattr(loop, "shim_call", lambda cwd, command="ls": ShimCall(7.0, False))
    fired: list = []
    line = loop.measure(Path("door"), tmp_path, tmp_path, calls=6, stop_after=2, trigger=lambda: fired.append(1))
    assert fired == [1]
    assert line == "fail_open_rows=1 connect_ms_p100=26.0 shim_dial_ms_p100=7.0 neutral_unknown=0 class_irreversible=1"
    assert LINE_RE.match(line)


def test_main_refuses_by_name_and_exits_zero_without_a_settings_home(monkeypatch, capsys) -> None:
    monkeypatch.setattr(swap_window_report, "resolve_settings_home", lambda: None)
    assert loop.main([]) == 0
    assert "refused: settings home unresolved" in capsys.readouterr().out


def test_main_refuses_when_no_door_is_installed(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(swap_window_report, "resolve_settings_home", lambda: tmp_path)
    assert loop.main([]) == 0
    assert "refused: no installed coordinator-invoke door" in capsys.readouterr().out
