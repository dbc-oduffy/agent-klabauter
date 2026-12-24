"""gil_yield.maybe_yield: sleeps zero seconds at most once per interval, per thread."""

from __future__ import annotations

import threading

import pytest

from coordinator_core.ops.dispatch_emit import gil_yield


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> dict:
    state = {"t": 100.0, "sleeps": []}
    monkeypatch.setattr(gil_yield, "_now", lambda: state["t"])
    monkeypatch.setattr(gil_yield, "_sleep", lambda s: state["sleeps"].append(s))
    monkeypatch.setattr(gil_yield, "_local", threading.local())
    return state


def test_first_call_only_stamps_the_clock(clock: dict) -> None:
    assert gil_yield.maybe_yield() is False
    assert clock["sleeps"] == []


def test_sleeps_at_most_once_per_interval(clock: dict) -> None:
    gil_yield.maybe_yield()
    for _ in range(15):
        clock["t"] += 0.0001
        gil_yield.maybe_yield(0.002)
    assert clock["sleeps"] == []
    clock["t"] += 0.002
    assert gil_yield.maybe_yield(0.002) is True
    assert clock["sleeps"] == [0]
    for _ in range(10):
        assert gil_yield.maybe_yield(0.002) is False
    assert clock["sleeps"] == [0]
    clock["t"] += 0.0021
    assert gil_yield.maybe_yield(0.002) is True
    assert clock["sleeps"] == [0, 0]


def test_default_interval_is_two_ms(clock: dict) -> None:
    assert gil_yield.DEFAULT_INTERVAL_S == 0.002
    gil_yield.maybe_yield()
    clock["t"] += 0.0019
    assert gil_yield.maybe_yield() is False
    clock["t"] += 0.0002
    assert gil_yield.maybe_yield() is True


def test_each_thread_keeps_its_own_stamp(clock: dict) -> None:
    gil_yield.maybe_yield()
    clock["t"] += 0.01
    seen: list[bool] = []
    t = threading.Thread(target=lambda: seen.append(gil_yield.maybe_yield()))
    t.start()
    t.join()
    assert seen == [False]
    assert gil_yield.maybe_yield() is True


def test_does_not_change_the_switch_interval() -> None:
    import sys

    before = sys.getswitchinterval()
    for _ in range(1000):
        gil_yield.maybe_yield(0.0)
    assert sys.getswitchinterval() == before


def test_prompt_fragments_scan_loop_calls_maybe_yield(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    calls = []
    monkeypatch.setattr(prompt_fragments, "maybe_yield", lambda: calls.append(1))
    spans, _dead = prompt_fragments._scan("const a = 'x'; const b = `t${1}`; // c\n" + "{}" * prompt_fragments._YIELD_MASK)
    assert calls
    assert spans == [(10, 13)]


def test_prompt_fragments_template_loop_calls_maybe_yield(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    calls: list[int] = []
    monkeypatch.setattr(prompt_fragments, "maybe_yield", lambda: calls.append(1))
    prompt_fragments._scan("`" + "\\n" * (50 * (prompt_fragments._YIELD_MASK + 1)) + "`")
    assert len(calls) >= 50


def test_hoist_repeated_fragments_yields_per_literal_and_keeps_output(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    sentence = "This sentence is long enough to be hoisted as a shared chunk. "
    script = "// anchor\n" + "".join(f"log('{sentence}n{i}');\n" for i in range(6))
    baseline = prompt_fragments._hoist_repeated_fragments(script, anchor="// anchor")
    calls: list[int] = []
    monkeypatch.setattr(prompt_fragments, "maybe_yield", lambda: calls.append(1))
    assert prompt_fragments._hoist_repeated_fragments(script, anchor="// anchor") == baseline
    assert len(calls) >= 12


def test_prompt_fragments_hoist_runs_loops_call_maybe_yield(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    run = " + ".join(f"_PF{i}" for i in range(6))
    body = f"a = {run};\nb = {run};\n"
    calls: list[int] = []
    monkeypatch.setattr(prompt_fragments, "maybe_yield", lambda: calls.append(1))
    monkeypatch.setattr(prompt_fragments, "_scan", lambda _src: ([], []))
    out, defs, _next, _scanned = prompt_fragments._hoist_runs(body, 100)
    assert defs
    assert len(calls) >= 6
