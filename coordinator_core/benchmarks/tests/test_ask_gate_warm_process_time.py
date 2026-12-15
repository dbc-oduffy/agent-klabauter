"""The warm ask_gate benchmark names its bar, splits warm calls into phases and gates on both sides of the bar.

Behaviour pinned: BAR_MS is the DR-344 500ms (never the sizing's 2s); the gate refuses a call at or over the bar,
a -32004 reply and a cold answer, and accepts a warm call under the bar (warmup calls are never gated); the phase
split bills repeated in-interpreter dispatches, every promised phase carrying figures and a named dominant phase.
The engine boot is the EM's measurement leg and is not driven here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.benchmarks import ask_gate_cold_route_second_call as cold
from coordinator_core.benchmarks import ask_gate_warm_process_time as bench


def _call(process_ms: float, code: int | None = None, source: str = "warm") -> dict:
    return {"process_ms": process_ms, "error_code": code, "reply_source": source}


def test_bar_is_the_dr_344_500ms_not_the_sizing_2s() -> None:
    assert bench.BAR_MS == 500.0
    assert bench.HUNG_PAST_CEILING_CODE == -32004


def test_gate_accepts_warm_calls_under_the_bar() -> None:
    assert bench.gate_failures([_call(120.0), _call(499.9)], warmup=0) == []


def test_gate_refuses_a_call_at_or_over_the_bar() -> None:
    assert bench.gate_failures([_call(500.0)], warmup=0)
    assert bench.gate_failures([_call(2000.0)], warmup=0)


def test_gate_refuses_a_32004_reply_even_when_fast() -> None:
    fails = bench.gate_failures([_call(10.0, code=-32004)], warmup=0)
    assert fails and "-32004" in fails[0]


def test_gate_refuses_a_cold_answer() -> None:
    assert bench.gate_failures([_call(10.0, source="cold")], warmup=0)


def test_warmup_calls_are_not_gated_but_later_ones_are() -> None:
    calls = [_call(9000.0, code=-32004), _call(900.0)]
    assert bench.gate_failures(calls, warmup=1)  # call 1 still over
    assert bench.gate_failures(calls[:1], warmup=1) == []


def test_error_code_is_read_from_json_or_bare_text() -> None:
    assert bench.error_code_of("") is None
    assert bench.error_code_of('{"error": {"code": -32004, "message": "x"}}') == -32004
    assert bench.error_code_of('{"result": {}}') is None
    assert bench.error_code_of("RPC error -32004: cold-await ceiling") == -32004


def test_dominant_phase_is_the_one_with_most_process_time() -> None:
    phases = {n: {"process_ms": 1.0} for n in bench.PHASES}
    phases["orphan_lookup"]["process_ms"] = 50.0
    assert bench.dominant_phase(phases) == "orphan_lookup"


@pytest.mark.cadence
def test_phase_split_bills_repeated_warm_calls_and_names_the_dominant_phase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    root, scratch = tmp_path / "repo", tmp_path / "scratch"
    root.mkdir()
    scratch.mkdir()
    sizing_rel = cold.build_fixture(root, 40)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(bench.__file__).resolve().parents[2]) + os.pathsep + env.get("PYTHONPATH", "")
    report = bench.phase_split(root, scratch, sizing_rel, cold.RUN_ID, env, 3)
    assert len(report["calls"]) == 3
    for call in report["calls"]:
        assert set(call["phases"]) == set(bench.PHASES)
        assert all(p["process_ms"] >= 0.0 for p in call["phases"].values())
        assert call["dominant_phase"] in bench.PHASES
        assert call["error_code"] != bench.HUNG_PAST_CEILING_CODE
    assert report["dominant_phase"] in bench.PHASES
    assert report["slowest_warm_call"] in (1, 2)
