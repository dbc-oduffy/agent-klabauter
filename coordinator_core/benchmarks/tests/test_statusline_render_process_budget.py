"""Standing gate: a statusline render with the session-cost field, by process time.

The status line redraws on every assistant message across every concurrent
session; a slow render blanks bars fleet-wide. This gate measures one render per
cost-field state and the field's increment over the same render with no
transcript_path, and the increment of a draw that reads a live workflow run.

UNIT: process time and spawn count from `batched_process_time_ms` (k=K_INVOCATIONS),
never wall clock (CLAUDE.md, The brightline). A mode's render cost is the driver's
full run minus its `--setup-only` run (cache staging, interpreter start, driver
imports), each the min over SAMPLES samples so peer load inflates neither term.
The field's increment is that render cost minus the baseline mode's.

The draws of every mode and both runs are interleaved, one of each per round in a
random order. Drawn in blocks, a change in box load between two blocks reads as
cost of the field.

THRESHOLDS: total render under 100ms in every mode; field increment at most
10ms throttled, 30ms after an append, 40ms for a backlog render (one byte budget).
Spawns are reported beside the times and not asserted on.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from coordinator_core.benchmarks.interleave import Primitive, run_interleaved
from coordinator_core.benchmarks.process_time import batched_process_time_ms
from coordinator_core.telemetry import op_latency

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

K_INVOCATIONS = 10
SAMPLES = 5
TOTAL_BUDGET_MS = 100.0
INCREMENT_BUDGET_MS = {"throttled": 10.0, "append": 30.0, "backlog": 40.0}

_DRIVER = "coordinator_core.benchmarks.statusline_render_full_path"


def _sample(workdir, mode: str, *extra: str) -> dict:
    result = batched_process_time_ms(
        [sys.executable, "-m", _DRIVER, str(workdir), "--mode", mode, *extra], k=K_INVOCATIONS
    )
    assert result["rc"] == 0, f"driver exited {result['rc']} in mode {mode}: {result!r}"
    return result


LIVE_INCREMENT_BUDGET_MS = 30.0
_MODES = ("baseline", "live", *INCREMENT_BUDGET_MS)
_RUNS = {"setup": ("--setup-only",), "full": ()}


def _draw_samples(workdir) -> dict:
    """SAMPLES results per (mode, run), one draw of each per round."""
    results = {(mode, run): [] for mode in _MODES for run in _RUNS}

    def primitive(mode: str, run: str) -> Primitive:
        def invoke() -> float:
            result = _sample(workdir, mode, *_RUNS[run])
            results[mode, run].append(result)
            return result["process_time_ms"]

        return Primitive(f"{mode}:{run}", invoke)

    run_interleaved([primitive(*key) for key in results], n=SAMPLES)
    return results


def _reduce_costs(results: dict) -> dict:
    costs = {}
    for mode in _MODES:
        low = {run: min(results[mode, run], key=lambda r: r["process_time_ms"]) for run in _RUNS}
        costs[mode] = {
            "ms": round(low["full"]["process_time_ms"] - low["setup"]["process_time_ms"], 3),
            "procs": round(low["full"]["procs_per_call"] - low["setup"]["procs_per_call"], 3),
            "samples_ms": {run: [r["process_time_ms"] for r in results[mode, run]] for run in _RUNS},
        }
    return costs


def _increment(costs: dict, mode: str) -> float:
    return round(costs[mode]["ms"] - costs["baseline"]["ms"], 3)


@pytest.fixture(scope="module")
def measurements(tmp_path_factory):
    workdir = tmp_path_factory.mktemp("statusline_render_budget")
    prepared = subprocess.run(
        [sys.executable, "-m", _DRIVER, str(workdir), "--prepare"], capture_output=True, text=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert prepared.returncode == 0, prepared.stderr
    origin = os.environ.get(op_latency.ORIGIN_ENV)
    try:
        costs = _reduce_costs(_draw_samples(workdir))
    finally:
        if origin is None:
            os.environ.pop(op_latency.ORIGIN_ENV, None)
        else:
            os.environ[op_latency.ORIGIN_ENV] = origin
    for mode, cost in costs.items():
        print(
            f"STATUSLINE-RENDER-BUDGET {mode}: render process time {cost['ms']}ms, "
            f"field increment {_increment(costs, mode)}ms, net procs {cost['procs']} "
            f"(k={K_INVOCATIONS}, min of {SAMPLES}), samples {cost['samples_ms']}"
        )
    return costs


def _made_up_results(extra) -> dict:
    """Flat samples plus `extra(mode, run, round)` ms."""
    return {
        (mode, run): [
            {"process_time_ms": (80.0 if run == "full" else 50.0) + extra(mode, run, i), "procs_per_call": 1.0}
            for i in range(SAMPLES)
        ]
        for mode in _MODES
        for run in _RUNS
    }


def test_a_load_rise_in_one_round_is_not_charged_to_the_field():
    costs = _reduce_costs(_made_up_results(lambda mode, run, i: 200.0 if i == 0 else 0.0))
    assert [_increment(costs, mode) for mode in INCREMENT_BUDGET_MS] == [0.0, 0.0, 0.0]


def test_a_real_throttled_cost_is_still_over_its_limit():
    costs = _reduce_costs(
        _made_up_results(lambda mode, run, i: 20.0 if (mode, run) == ("throttled", "full") else 0.0)
    )
    assert _increment(costs, "throttled") == 20.0 > INCREMENT_BUDGET_MS["throttled"]


def test_a_real_live_run_cost_is_still_over_its_limit() -> None:
    costs = _reduce_costs(
        _made_up_results(lambda mode, run, i: 40.0 if (mode, run) == ("live", "full") else 0.0)
    )
    assert _increment(costs, "live") == 40.0 > LIVE_INCREMENT_BUDGET_MS


def test_every_round_draws_each_run_of_each_mode_once(monkeypatch):
    drawn = []

    def recorder(workdir, mode, *extra):
        drawn.append((mode, extra))
        return {"process_time_ms": 1.0, "procs_per_call": 1.0}

    monkeypatch.setitem(globals(), "_sample", recorder)
    monkeypatch.setenv(op_latency.ORIGIN_ENV, "test")
    _draw_samples("unused")
    every = {(mode, extra) for mode in _MODES for extra in _RUNS.values()}
    rounds = [drawn[i : i + len(every)] for i in range(0, len(drawn), len(every))]
    assert len(rounds) == SAMPLES
    assert all(len(r) == len(every) and set(r) == every for r in rounds)


@pytest.mark.parametrize("mode", _MODES)
def test_render_is_under_the_total_budget(measurements, mode):
    ms = measurements[mode]["ms"]
    assert ms < TOTAL_BUDGET_MS, f"{mode} render {ms}ms is over {TOTAL_BUDGET_MS}ms: {measurements!r}"


@pytest.mark.parametrize("mode", list(INCREMENT_BUDGET_MS))
def test_cost_field_increment_is_within_its_budget(measurements, mode):
    increment = measurements[mode]["ms"] - measurements["baseline"]["ms"]
    budget = INCREMENT_BUDGET_MS[mode]
    assert increment <= budget, (
        f"{mode}: cost field adds {round(increment, 3)}ms over baseline, budget {budget}ms: {measurements!r}"
    )


def test_live_run_increment_is_within_its_budget(measurements):
    increment = _increment(measurements, "live")
    assert increment <= LIVE_INCREMENT_BUDGET_MS, (
        f"live run adds {increment}ms over baseline, budget {LIVE_INCREMENT_BUDGET_MS}ms: {measurements!r}"
    )
