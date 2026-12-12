"""Perf gate: `land_run.script_read` and the whole span it holds (script_read check to the `land_run.dirty_scan`
mark) stay within 200ms `process_time_ms` and one spawn, on a 372559-byte ask-run script, cold (fresh
interpreter child) and warm. `child_cpu_ms` is recorded and not added. A git callee's tree CPU, from
`process_time.single_invocation_tree_process_time`, is also within 200ms. Each attempt is judged alone."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.benchmarks import land_run_leg_budget_profile as lb

pytestmark = [pytest.mark.spawns_process]

SCRIPT_READ_BAR_MS = 200.0
SCRIPT_READ_SPAWNS = 1


def _bind(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("COORDINATOR_INVOCATION_ORIGIN", "COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.setenv(name, "x")


def _describe(rows: list) -> str:
    lines = []
    for r in rows:
        lines.append(f"{r.axis}: {r.process_time_ms:.1f}ms + child {r.child_cpu_ms:.1f}ms, {r.spawns} spawns, engine={r.attribution.get('engine')}")
        for s in r.attribution.get("steps", [])[:6]:
            lines.append(f"    step {s['step']} {s['outer_ms']:.1f}ms {s['outer_spawns']} spawns")
        if "imports" in r.attribution:
            imp = r.attribution["imports"]
            lines.append(f"    imports {imp['process_time_ms']:.1f}ms over {imp['cold_imports']} cold loads; unattributed {r.attribution['unattributed_ms']:.1f}ms")
        for site, n in r.attribution.get("spawn_sites", {}).items():
            lines.append(f"    spawn x{n} at {site}")
        for callee in r.attribution.get("git_callees") or []:
            shown = " ".join(str(part) for part in (callee.get("argv") or [])[:4])
            lines.append(f"    git {shown} tree {callee.get('process_time_ms')}ms")
    return "\n".join(lines)


@pytest.mark.parametrize("cold", [True, False], ids=["cold", "warm"])
def test_script_read_leg_and_span_stay_within_the_bar_on_a_1028da_size_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cold: bool) -> None:
    _bind(monkeypatch)
    rows = lb.run_script_read_bar(tmp_path, cold=cold)
    by_axis = {r.axis: r for r in rows}
    assert {lb.AXIS_SCRIPT_READ_LEG, lb.AXIS_SCRIPT_READ_SPAN} <= set(by_axis), _describe(rows)
    for axis in (lb.AXIS_SCRIPT_READ_LEG, lb.AXIS_SCRIPT_READ_SPAN):
        row = by_axis[axis]
        assert row.attribution["reached"] is True, f"{axis} never closed at dirty_scan: {_describe(rows)}"
        assert row.process_time_ms <= SCRIPT_READ_BAR_MS, (
            f"{axis} spent {row.process_time_ms:.1f}ms process_time_ms over the {SCRIPT_READ_BAR_MS:.0f}ms bar\n{_describe(rows)}"
        )
        assert row.spawns <= SCRIPT_READ_SPAWNS, f"{axis} spawned {row.spawns} over {SCRIPT_READ_SPAWNS}\n{_describe(rows)}"
    span = by_axis[lb.AXIS_SCRIPT_READ_SPAN]
    for attempt in span.attribution["attempts"]:
        assert attempt["process_time_ms"] <= SCRIPT_READ_BAR_MS, _describe(rows)
        assert attempt["spawns"] <= SCRIPT_READ_SPAWNS, _describe(rows)
    for attempt in by_axis[lb.AXIS_SCRIPT_READ_LEG].attribution["attempts"]:
        assert attempt["process_time_ms"] <= SCRIPT_READ_BAR_MS, _describe(rows)
        assert attempt["spawns"] <= SCRIPT_READ_SPAWNS, _describe(rows)
    for callee in span.attribution.get("git_callees") or []:
        assert callee["process_time_ms"] <= SCRIPT_READ_BAR_MS, _describe(rows)


def test_the_fixture_script_is_the_1028da_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(monkeypatch)
    from contextlib import ExitStack

    with lb.fixture_settings_home(tmp_path), ExitStack() as stack:
        fx = lb.build_script_read_bar_fixture(tmp_path, stack)
        assert (fx["root"] / fx["script"]).stat().st_size == lb.SCRIPT_READ_BAR_BYTES == 372559


def test_the_gate_refuses_rows_measured_on_the_real_path_once_pushed_over_the_bar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    _bind(monkeypatch)
    rows = lb.run_script_read_bar(tmp_path, cold=False)
    assert lb.bar_verdict(rows) == []
    span = next(r for r in rows if r.axis == lb.AXIS_SCRIPT_READ_SPAN)
    over_ms = dataclasses.replace(span, process_time_ms=SCRIPT_READ_BAR_MS + 1.0)
    over_spawns = dataclasses.replace(span, spawns=SCRIPT_READ_SPAWNS + 1)
    assert lb.bar_verdict([over_ms]) and lb.bar_verdict([over_spawns])
