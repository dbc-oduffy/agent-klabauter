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


LEG_READ_BAR_MS = 50.0  # the script read itself: windows only, never the whole composed script


def _marker_script(tmp_path: Path, *, size: int, inline_tail: bool = False, manifest: bool = True) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER
    from coordinator_core.ops.dispatch_emit.commit_request import MARKER_PREFIX

    head = "// emitted\n" + (f"{ASK_MANIFEST_MARKER}state/m.json\n" if manifest else "")
    tail = f"{MARKER_PREFIX}{{}}\n" if inline_tail else ""
    filler = "  const x = await agent('row', { model: 'sonnet' });\n"
    body = filler * max(0, (size - len(head) - len(tail)) // len(filler))
    path = tmp_path / "script.mjs"
    path.write_text(head + body + tail, encoding="utf-8")
    return path


def test_the_landing_text_of_a_big_script_reads_only_the_two_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER
    from coordinator_core.ops.dispatch_emit.commit_request import MARKER_PREFIX

    script = _marker_script(tmp_path, size=lb.SCRIPT_READ_BAR_BYTES, inline_tail=True)
    read_bytes: list = []
    real_open = Path.open

    def spy_open(self, mode="r", *a, **k):
        fh = real_open(self, mode, *a, **k)
        if self != script:
            return fh

        class _Counting:
            def __enter__(s):
                return s

            def __exit__(s, *exc):
                fh.close()

            def read(s, n=-1):
                data = fh.read(n)
                read_bytes.append(len(data))
                return data

            def seek(s, *args):
                return fh.seek(*args)

        return _Counting()

    def no_whole_read(self, *a, **k):
        raise AssertionError("the whole composed script was read")

    monkeypatch.setattr(Path, "open", spy_open)
    monkeypatch.setattr(Path, "read_text", no_whole_read)
    monkeypatch.setattr(Path, "read_bytes", no_whole_read)
    text = land_run._landing_marker_text(script)
    lines = text.split("\n")
    assert len(lines) == 2 and lines[0].startswith(ASK_MANIFEST_MARKER) and lines[1].startswith(MARKER_PREFIX)
    assert sum(read_bytes) <= 2 * (land_run.LANDING_MARKER_WINDOW + 1) < lb.SCRIPT_READ_BAR_BYTES // 2


def test_the_landing_text_reads_a_big_script_inside_the_leg_bar(tmp_path: Path) -> None:
    import time

    from coordinator_core.ops.dispatch_emit import land_run

    script = _marker_script(tmp_path, size=lb.SCRIPT_READ_BAR_BYTES, inline_tail=True)
    land_run._landing_marker_text(script)
    best = float("inf")
    for _ in range(5):
        t0 = time.process_time()
        land_run._landing_marker_text(script)
        best = min(best, (time.process_time() - t0) * 1000.0)
    assert best <= LEG_READ_BAR_MS, f"{best:.1f}ms over {LEG_READ_BAR_MS:.0f}ms"


def test_both_markers_survive_the_windowed_read_and_a_markerless_big_script_asks_for_a_whole_read(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.ops.dispatch_emit.commit_request import MARKER_PREFIX, parse_manifest_marker

    both = land_run._landing_marker_text(_marker_script(tmp_path, size=300000, inline_tail=True))
    assert parse_manifest_marker(both) == "state/m.json"
    assert any(ln.startswith(MARKER_PREFIX) for ln in both.splitlines())
    assert land_run._landing_marker_text(_marker_script(tmp_path, size=300000, manifest=False)) is None
    small = land_run._landing_marker_text(_marker_script(tmp_path, size=2000, manifest=False))
    assert small == ""


def test_a_missing_script_still_raises_file_not_found(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    with pytest.raises(FileNotFoundError):
        land_run._landing_marker_text(tmp_path / "gone.mjs")


def test_the_land_leg_never_reads_the_whole_script_and_holds_the_leg_bar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(monkeypatch)
    whole_reads: list = []
    real_read_text = Path.read_text

    def spy_read_text(self, *a, **k):
        import sys

        if sys._getframe(1).f_code.co_name != "_script_micro" and self.name.endswith(".mjs") and self.stat().st_size > 100000:
            whole_reads.append(str(self))
        return real_read_text(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    rows = lb.run_script_read_bar(tmp_path, cold=False)
    leg = next(r for r in rows if r.axis == lb.AXIS_SCRIPT_READ_LEG)
    assert whole_reads == [], f"land_run read the whole composed script: {whole_reads}"
    assert leg.process_time_ms <= LEG_READ_BAR_MS, f"{leg.process_time_ms:.1f}ms\n{_describe(rows)}"
