"""land_run_leg_budget_profile: parse counting, the kill gate, and the row shape over a small fixture."""

from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path

from coordinator_core.benchmarks import land_run_leg_budget_profile as lb


import pytest

pytestmark = pytest.mark.complete


def _bind_env(monkeypatch) -> None:
    for name in ("COORDINATOR_INVOCATION_ORIGIN", "COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.setenv(name, "x")


def test_census_lists_the_landing_path_legs() -> None:
    census = lb.census_legs()
    assert len(census) >= 13
    assert {"peer_hunk_gate.co_declared_peer_holds", "land_run.commit", "land_run.script_read",
            "landing_integrity.since_base_findings"} <= set(census)
    prof = lb.Profiler(attribute=False)
    by_leg = {r.attribution["leg"]: r for r in lb.leg_rows(prof, 0.0, 0)}
    assert by_leg["land_run._integrity.landing_test_gate"].attribution["excepted"] is True
    assert by_leg["land_run.commit"].attribution["excepted"] is False


def test_leg_costs_sum_repeat_calls_and_leg_rows_mark_unreached() -> None:
    prof = lb.Profiler(attribute=False)
    prof.marks = [("a", 10.0, 1, 2), ("b", 30.0, 3, 5), ("a", 40.0, 3, 9)]
    costs = prof.leg_costs(end_ms=100.0, end_spawns=7, end_reads=20)
    assert costs["a"] == {"process_time_ms": 80.0, "spawns": 6, "reads": 14, "calls": 2}
    assert costs["b"] == {"process_time_ms": 10.0, "spawns": 0, "reads": 4, "calls": 1}
    prof.marks = [("land_run.commit", 5.0, 0, 0), ("extra.leg", 6.0, 0, 3)]
    by_leg = {r.attribution["leg"]: r for r in lb.leg_rows(prof, 9.0, 2, 4)}
    assert by_leg["land_run.commit"].reads == 3 and by_leg["extra.leg"].reads == 1
    assert by_leg["land_run.commit"].attribution["measured"] is True
    assert by_leg["extra.leg"].attribution["in_census"] is False
    unreached = by_leg["land_run.script_read"]
    assert unreached.attribution["not_reached"] is True and unreached.process_time_ms == 0.0 and unreached.spawns == 0
    assert unreached.reads == 0


def test_read_counter_counts_opens_only_while_armed(tmp_path: Path) -> None:
    target = tmp_path / "f.txt"
    target.write_text("x", encoding="utf-8")
    try:
        target.read_text(encoding="utf-8")
        assert lb._ReadCounter.armed is False
        lb.arm_read_counter()
        before = lb._ReadCounter.count
        assert before == 0
        target.read_text(encoding="utf-8")
        target.read_text(encoding="utf-8")
        assert lb.disarm_read_counter() >= 2
        seen = lb._ReadCounter.count
        target.read_text(encoding="utf-8")
        assert lb._ReadCounter.count == seen
    finally:
        lb._ReadCounter.armed = False


def test_profile_land_counts_reads_per_leg_and_leaves_counter_disarmed(tmp_path: Path) -> None:
    target = tmp_path / "f.txt"
    target.write_text("x", encoding="utf-8")

    def call(_root, _base):
        from coordinator_core.ops.dispatch_emit import land_deadline

        land_deadline.check("land_run.script_read")
        target.read_text(encoding="utf-8")
        target.read_text(encoding="utf-8")
        land_deadline.check("land_run.integrity")
        return {}

    rows = lb.profile_land(tmp_path, "0" * 40, attribute=False, call=call, legs=True)
    by_axis = {r.axis: r for r in rows}
    assert by_axis[lb.LEG_AXIS_PREFIX + lb.LEG_SCRIPT_READ].reads >= 2
    assert by_axis[lb.WHOLE_OP].reads >= by_axis[lb.LEG_AXIS_PREFIX + lb.LEG_SCRIPT_READ].reads
    assert lb._ReadCounter.armed is False


def test_live_siblings_json_covers_every_census_leg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _bind_env(monkeypatch)
    lb.main(["--live-siblings", "2", "--tracked", "20", "--chain", "3", "--json", "--dir", str(tmp_path)])
    rows = json.loads(capsys.readouterr().out)
    legs = {r["axis"][len(lb.LEG_AXIS_PREFIX):]: r for r in rows if r["axis"].startswith(lb.LEG_AXIS_PREFIX)}
    assert set(lb.census_legs()) <= set(legs)
    for leg, row in legs.items():
        assert row["process_time_ms"] >= 0.0 and row["spawns"] >= 0
        assert isinstance(row["reads"], int) and row["reads"] >= 0
        assert row["attribution"]["measured"] != row["attribution"]["not_reached"]
    assert legs["land_run.script_read"]["attribution"]["measured"] is True
    assert legs["land_run.script_read"]["reads"] > 0
    whole = rows[0]["attribution"]
    assert rows[0]["axis"] == lb.WHOLE_OP and whole["live_siblings"] == 2
    assert set(whole["live_sibling_outcomes"]) == {"s0", "s1"}
    reached = {leg for leg, row in legs.items() if row["attribution"]["measured"]}
    assert reached == ({s["leg"] for s in whole["legs"]} | {s["to"] for s in whole["legs"]}) - {"start", "end"}


def test_live_siblings_arm_reads_the_unlanded_siblings_spines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_env(monkeypatch)
    rows = lb.run_live(tmp_path, 1, 3, tracked=20, chain=3, attribute=False)
    spine = next(r for r in rows if r.axis == lb.AXIS_SPINE)
    assert spine.spine_parses > 0 and spine.reads > 0


def test_live_siblings_attribute_profiles_per_leg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_env(monkeypatch)
    rows = lb.run_live(tmp_path, 1, 0, tracked=20, chain=3, attribute=True)
    script_read = next(r for r in rows if r.axis == lb.LEG_AXIS_PREFIX + lb.LEG_SCRIPT_READ)
    assert script_read.attribution["top_functions"]


def test_parse_counter_counts_sizing_and_spine_not_other_text() -> None:
    counter = lb.SpineParseCounter()
    counter.see(f"{lb.SIZING_MARK}\nplan: x.md\n")
    counter.see("- id: S0\n  writes: []\n")
    counter.see("unrelated: 1\n")
    counter.see(b"- id: S1\n")
    assert (counter.sizing, counter.plan, counter.total) == (1, 2, 3)


def test_kill_gate_pins_both_sides() -> None:
    over = [lb.AxisRow(lb.WHOLE_OP, lb.BAR_MS + 1)]
    under = [lb.AxisRow(lb.WHOLE_OP, lb.BAR_MS), lb.AxisRow(lb.AXIS_HOLDS, lb.BAR_MS * 4)]
    assert lb.kill_gate(over) is True
    assert lb.kill_gate(under) is False


def test_rows_over_small_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("COORDINATOR_INVOCATION_ORIGIN", "COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.setenv(name, "x")
    siblings = 2
    rows = lb.run(tmp_path, siblings, tracked=20, chain=3, attribute=False)
    by_axis = {r.axis: r for r in rows}
    assert {lb.WHOLE_OP, lb.AXIS_READ_TO_INTEGRITY, lb.AXIS_HOLDS, lb.AXIS_SPINE} <= set(by_axis)
    for row in rows:
        assert row.process_time_ms >= 0.0 and row.spawns >= 0
        assert row.attribution["siblings"] == siblings
    holds = by_axis[lb.AXIS_HOLDS]
    assert holds.attribution["measured"] is True
    assert holds.spine_parses >= siblings
    whole = by_axis[lb.WHOLE_OP]
    assert whole.spine_parses >= holds.spine_parses
    assert whole.attribution["sizing_parses"] >= siblings and whole.attribution["plan_parses"] == 0


def test_claims_fixture_yields_receipts_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _bind_env(monkeypatch)
    lb.main(["--claims", "6", "--siblings", "0", "--tracked", "20", "--chain", "3", "--json", "--dir", str(tmp_path)])
    rows = json.loads(capsys.readouterr().out)
    by_axis = {r["axis"]: r for r in rows}
    for axis in (lb.WHOLE_OP, lb.AXIS_RECEIPTS, lb.LEG_AXIS_PREFIX + lb.LEG_RECEIPTS):
        row = by_axis[axis]
        assert row["process_time_ms"] >= 0.0 and row["spawns"] >= 0
        assert row["attribution"]["claims"] == 6
    receipts = by_axis[lb.AXIS_RECEIPTS]["attribution"]
    assert receipts["measured"] is True and receipts["calls"] == 1
    assert by_axis[lb.LEG_AXIS_PREFIX + lb.LEG_RECEIPTS]["process_time_ms"] == by_axis[lb.AXIS_RECEIPTS]["process_time_ms"]


def test_add_claims_spreads_foreign_claims_and_holds_one_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_env(monkeypatch)
    from coordinator_core.session import core as session_core
    from coordinator_core.tests.git_seed import seeded_repo

    repo = seeded_repo(tmp_path, readme="x")
    assert lb.add_claims(repo, 7) == 7
    hub = Path(session_core.sessions_dir(str(repo)))
    counts = {cls: len(list((hub / cls).iterdir())) for cls in lb.FOREIGN_CLAIM_CLASSES}
    assert sorted(counts.values()) == [2, 2, 3]
    mine = hub / "handoff-claims" / lb.CLAIM_BATON / "session_id"
    assert mine.read_text(encoding="utf-8") == lb.SELF
    assert (repo / "state" / "handoffs" / lb.CLAIM_BATON).is_file()


def test_install_meters_mark_and_check_and_undoes_both() -> None:
    from coordinator_core.ops.dispatch_emit import land_deadline

    real = (land_deadline.check, land_deadline.mark)
    prof = lb.Profiler(attribute=False, per_leg=True)
    undo = lb._install(prof)
    try:
        land_deadline.mark("land_run.receipts")
        land_deadline.check("land_run.integrity")
    finally:
        undo()
    assert [m[0] for m in prof.marks] == ["land_run.receipts", "land_run.integrity"]
    assert (land_deadline.check, land_deadline.mark) == real


def test_bar_script_text_is_exactly_the_requested_size_and_names_the_manifest() -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER
    from coordinator_core.ops.dispatch_emit.commit_request import parse_manifest_marker

    for size in (lb.SCRIPT_READ_BAR_BYTES, 4000, 4001, 4002):
        text = lb.bar_script_text("state/warp/r/manifest.json", size)
        assert len(text.encode("utf-8")) == size
        assert parse_manifest_marker(text) == "state/warp/r/manifest.json"
    assert ASK_MANIFEST_MARKER in lb.bar_script_text("m.json", 400)


def test_bar_verdict_pins_both_sides_of_the_bar() -> None:
    def row(ms: float, spawns: int, child: float = 0.0, reached: bool = True, git: list | None = None) -> lb.AxisRow:
        return lb.AxisRow(
            lb.AXIS_SCRIPT_READ_SPAN, ms, spawns, 0,
            {"reached": reached, "attempts": [{"process_time_ms": ms, "spawns": spawns}], "git_callees": git or []},
            0, child,
        )

    assert lb.bar_verdict([row(lb.SCRIPT_READ_BAR_MS, lb.SCRIPT_READ_BAR_SPAWNS)]) == []
    assert lb.bar_verdict([row(150.0, 1, child=60.0)]) == []
    assert any("over 200ms" in line for line in lb.bar_verdict([row(lb.SCRIPT_READ_BAR_MS + 0.1, 1)]))
    assert any("2 spawns" in line for line in lb.bar_verdict([row(10.0, 2)]))
    assert any("not reached" in line for line in lb.bar_verdict([row(0.0, 0, reached=False)]))
    inside = [{"argv": ["git", "status"], "process_time_ms": lb.SCRIPT_READ_BAR_MS}]
    over = [{"argv": ["git", "status"], "process_time_ms": lb.SCRIPT_READ_BAR_MS + 1.0}]
    assert lb.bar_verdict([row(10.0, 1, git=inside)]) == []
    assert any("git" in line and "over 200ms" in line for line in lb.bar_verdict([row(10.0, 1, git=over)]))


def test_git_tree_costs_measure_each_distinct_argv_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.benchmarks.process_time as process_time

    seen: list = []

    def fake(cmd, env=None, cwd=None, stdout_path=None, stderr_path=None) -> dict:
        seen.append((list(cmd), cwd))
        return {"process_time_ms": 12.5, "procs": 1, "rc": 0, "wall_ms": 1.0, "k": 1, "stdout_path": None, "stderr_path": None}

    monkeypatch.setattr(process_time, "single_invocation_tree_process_time", fake)
    costs = lb._git_tree_costs(tmp_path, [["git", "status"], ["git", "status"], ["git", "rev-parse", "HEAD"]])
    assert seen == [(["git", "status"], str(tmp_path)), (["git", "rev-parse", "HEAD"], str(tmp_path))]
    assert costs[0]["process_time_ms"] == 12.5 and costs[1]["argv"] == ["git", "rev-parse", "HEAD"]
    assert lb._git_command(["C:/Program Files/Git/cmd/git.exe", "status"]) == ["C:/Program Files/Git/cmd/git.exe", "status"]
    assert lb._git_command(["python", "-c", "pass"]) is None


def test_step_meter_records_only_inside_the_span_and_splits_outer_from_nested() -> None:
    import types

    prof = lb.Profiler(attribute=False)
    mod = types.ModuleType("stepmeter_fixture_mod")
    mod.inner = lambda: 1
    mod.outer = lambda: mod.inner() + 1
    import sys

    sys.modules["stepmeter_fixture_mod"] = mod
    meter = lb.StepMeter(prof)
    meter.pending = [("stepmeter_fixture_mod", "inner"), ("stepmeter_fixture_mod", "outer")]
    undo = meter.install()
    try:
        assert mod.outer() == 2 and meter.rows == []
        prof.in_span = True
        assert mod.outer() == 2
    finally:
        undo()
        sys.modules.pop("stepmeter_fixture_mod", None)
    assert [(r["step"], r["nested"]) for r in meter.rows] == [("stepmeter_fixture_mod.inner", True), ("stepmeter_fixture_mod.outer", False)]
    assert {e["step"]: e["calls"] for e in meter.table()} == {"stepmeter_fixture_mod.inner": 1, "stepmeter_fixture_mod.outer": 1}
    assert mod.outer.__name__ == "<lambda>"


def test_profiler_stops_at_the_named_mark_and_keeps_the_span_attempt() -> None:
    prof = lb.Profiler(attribute=False, stop_at=lb.LEG_DIRTY_SCAN)
    prof.mark(lb.LEG_SCRIPT_READ)
    assert prof.in_span is True
    with pytest.raises(lb.StopBeforeCommit):
        prof.mark(lb.LEG_DIRTY_SCAN)
    assert prof.in_span is False
    attempts = lb._spans(prof)
    assert len(attempts) == 1 and attempts[0]["spawns"] == 0 and attempts[0]["child_cpu_ms"] >= 0.0


def test_script_read_bar_rows_reach_the_dirty_scan_mark_on_the_1028da_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_env(monkeypatch)
    rows = lb.run_script_read_bar(tmp_path, cold=False)
    by_axis = {r.axis: r for r in rows}
    leg, span = by_axis[lb.AXIS_SCRIPT_READ_LEG], by_axis[lb.AXIS_SCRIPT_READ_SPAN]
    assert leg.attribution["reached"] and span.attribution["reached"], span.attribution["outcome"]
    assert span.attribution["micro"]["script_bytes"] == lb.SCRIPT_READ_BAR_BYTES
    assert {s["step"] for s in span.attribution["steps"]} >= {"commit_request.parse_manifest_marker", "land_run._reconcile_prep", "land_run._ledger_gate"}
    assert span.attribution["engine"] == "warm" and len(span.attribution["attempts"]) == 1


def test_script_mode_mints_no_token_into_the_outer_settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The fixture's sibling tokens land in the run's own settings home under the workdir;
    before, 56 script runs left 28000 tokens in the real machine-local engine-records store."""
    _bind_env(monkeypatch)
    outer = tmp_path / "outer-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(outer))
    work = tmp_path / "work"
    work.mkdir()
    lb.main(["--siblings", "2", "--tracked", "20", "--chain", "3", "--json", "--dir", str(work)])
    capsys.readouterr()
    assert not list(outer.rglob("*.json"))
    assert lb.os.environ["COORDINATOR_SETTINGS_HOME"] == str(outer)


def test_peer_hunk_gate_rows_carry_a_cprofile_top20(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_env(monkeypatch)
    rows = lb.run(tmp_path, 1, tracked=lb.PARK_TRACKED, chain=lb.PARK_CHAIN, attribute=False)
    for axis in (lb.AXIS_HOLDS, lb.AXIS_SPINE):
        row = next(r for r in rows if r.axis == axis)
        assert row.attribution["measured"] is True
        assert row.attribution["calls"]
        tops = row.attribution["top_functions"]
        assert 1 <= len(tops) <= 20
        assert {"cum_ms", "fn", "calls", "self_ms"} <= set(tops[0])


def test_gate_admit_row_covers_acquisition_only_and_spawns_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_env(monkeypatch)
    rows = lb.run(tmp_path, 1, tracked=lb.PARK_TRACKED, chain=lb.PARK_CHAIN, attribute=False)
    admit = next(r for r in rows if r.axis == lb.AXIS_ADMIT)
    assert admit.attribution["measured"] is True and len(admit.attribution["calls"]) == 1
    assert admit.spawns == 0


def test_live_siblings_gate_admit_spawns_nothing_under_contention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_env(monkeypatch)
    rows = lb.run_live(tmp_path, 2, 0, tracked=20, chain=3, attribute=False)
    admit = next(r for r in rows if r.axis == lb.AXIS_ADMIT)
    assert admit.attribution["measured"] is True
    assert admit.spawns == 0


def test_timed_entry_records_a_raising_acquisition_and_never_the_guarded_block() -> None:
    from contextlib import contextmanager

    prof = lb.Profiler(attribute=False)

    @contextmanager
    def gate(fail: bool):
        if fail:
            raise TimeoutError("queued")
        yield 7

    wrapped = prof.timed_entry(lb.AXIS_ADMIT, gate)
    with wrapped(False) as got:
        assert got == 7
        assert len(prof.calls[lb.AXIS_ADMIT]) == 1  # recorded at the yield, before the block ran
    with pytest.raises(TimeoutError):
        with wrapped(True):
            pass
    assert len(prof.calls[lb.AXIS_ADMIT]) == 2


def test_reverify_park_replay_pins_a_no_launch_spawn_and_a_failed_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import land_leg_record

    _bind_env(monkeypatch)
    lb.declare_benchmark_origin()
    lb._bind_session()
    calls: list = []

    def no_launch(*_a, **_k) -> bool:
        calls.append(True)
        return True

    def failed(*_a, **_k) -> bool:
        calls.append(False)
        return False

    def once(parent: Path, spawn) -> dict:
        with ExitStack() as stack:
            root, base = lb.build_land_fixture(
                parent, mode="clean", tracked=lb.PARK_TRACKED, chain=lb.PARK_CHAIN, stack=stack,
            )
            stack.enter_context(lb._siblings_live())
            return lb.reverify_park_replay(root, base, spawn=spawn)

    yes = once(tmp_path / "yes", no_launch)
    assert calls == [True]
    assert yes["parked"] is True and yes["queued_for_resume"] is True
    assert yes["leg_record_outcome"] == land_leg_record.OUTCOME_HALT
    assert yes["halted_json_on_park"] is False and yes["halt_write_indeterminate"] is False

    calls.clear()
    no = once(tmp_path / "no", failed)
    assert calls == [False]
    assert no["parked"] is False and no["queued_for_resume"] is False
