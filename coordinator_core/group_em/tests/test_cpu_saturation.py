"""cpu_saturation: streak, wake line, CPU-orphan predicate, thresholds."""

from __future__ import annotations

from types import SimpleNamespace

from coordinator_core.bash_guards._host_probe import ctime_units_per_second
from coordinator_core.group_em import cpu_saturation as cs

PER_S = ctime_units_per_second()
NOW = 10_000 * PER_S


def _orphan(pid=10, ppid=5, age_s=600, name="burn.exe"):
    return SimpleNamespace(pid=pid, ppid=ppid, ctime=NOW - age_s * PER_S, name=name)


def test_fires_once_after_n_ticks_and_rearms() -> None:
    state, fires = None, []
    for busy in (99, 99, 99, 99, 50, 99, 99, 99):
        state, fire = cs.next_state(state, busy, 90, n=3)
        fires.append(fire)
    assert fires == [False, False, True, False, False, False, False, True]


def test_at_threshold_none_and_malformed_do_not_count() -> None:
    assert cs.next_state({"count": 2}, 89.9, 90, 3) == ({"count": 0}, False)
    assert cs.next_state({"count": 2}, 90, 90, 3) == ({"count": 3}, True)  # at threshold counts
    assert cs.next_state({"count": 2}, None, 90, 3) == ({"count": 0}, False)
    assert cs.next_state({"count": 2}, "x", 90, 3) == ({"count": 0}, False)
    for bad in (None, "x", {"count": True}, {"count": -1}, {}):
        assert cs.next_state(bad, 99, 90, 3) == ({"count": 1}, False)


def test_saturation_line_names_box_and_top() -> None:
    top = [{"name": "ffmpeg", "pid": 7, "cpu": 380, "session": "s-1", "repo": "agent-klabauter"}, {"comm": "node", "pid": 8, "pct": 50.0}]
    line = cs.saturation_line("gipsy", 97.4, 3, top, 38.46, 10)
    assert line == (
        "SATURATION box=gipsy busy=97% load5=38.5 cores=10 ticks=3 "
        "top: ffmpeg[7](380%) s-1@agent-klabauter, node[8](50%) -- decide what to kill"
    )
    assert cs.saturation_line("a", None, 3, None) == (
        "SATURATION box=a busy=? load5=? cores=? ticks=3 top: none -- decide what to kill")
    assert "busy=412%" in cs.saturation_line("a", 412.0, 3, None)


_BARE = "SATURATION box=a busy=97% load5=? cores=? ticks=3 {}top: none -- decide what to kill"


def _storm_line(*storm):
    return cs.saturation_line("a", 97.0, 3, None, storm=storm[0]) if storm else cs.saturation_line("a", 97.0, 3, None)


def test_saturation_line_storm_absent_leaves_line_unchanged() -> None:
    assert _storm_line() == _BARE.format("")
    assert _storm_line(None) == _BARE.format("")


def test_saturation_line_storm_segment_precedes_top() -> None:
    kind = {"kind": "git.exe status", "count": 120, "cpu_pct": 9.2, "session": "8c9b80f1", "repo": "agent-klabauter"}
    storm = {"window_s": 3.0, "starts_per_s": 53.0, "short_lived_pct": 23.4, "kernel_pct": 51, "unattributed_pct": 16,
             "kinds": [kind] * 6}
    entry = "git.exe status x120 9% 8c9b80f1@agent-klabauter"
    assert _storm_line(storm) == _BARE.format(
        "storm: 3s starts>=53.0/s short-lived=23% kernel=51% unattributed=16% kinds: "
        + ", ".join([entry] * 5) + " ")


def test_saturation_line_storm_missing_or_bad_fields_and_empty_kinds() -> None:
    blank = "storm: ?s starts>=?/s short-lived=?% kernel=?% unattributed=?% kinds: "
    assert _storm_line({}) == _BARE.format(blank + "none ")
    assert _storm_line({"starts_per_s": "x", "kernel_pct": True, "kinds": []}) == _BARE.format(blank + "none ")
    assert _storm_line({"kinds": [{"count": "3"}]}) == _BARE.format(blank + "? x? ?% ?@? ")


def test_saturation_line_storm_kind_names_stay_one_line_and_cut() -> None:
    line = _storm_line({"kinds": [{"kind": "py\n\t " + "k" * 80}]})
    assert "\n" not in line and "\t" not in line
    assert f"kinds: py {'k' * 57} x?" in line


def test_saturation_line_storm_non_dict_is_unmeasured_and_never_raises() -> None:
    for bad in (False, "x", 0, [], {"window_s": 10**400}):
        assert _storm_line(bad) == _BARE.format("storm: unmeasured ")


def _row(box_id="mini", sampled_at=1000.0, load5=38.0, cores=10, os="Darwin", cpu_pct=None, stale=False, local=None):
    return {"box_id": box_id, "alias": box_id, "stale": stale, "sampled_at": sampled_at, "os": os,
            "cpu_pct": cpu_pct, "load5": load5, "cores": cores, "top_cpu": [], **({"local": local} if local is not None else {})}


def test_box_busy_pct_prefers_load_over_cores_off_windows() -> None:
    assert cs.box_busy_pct(_row()) == 380.0
    assert cs.box_busy_pct(_row(load5=None, cpu_pct=55.0)) == 55.0
    assert cs.box_busy_pct(_row(os="Windows", cpu_pct=20.0)) == 20.0
    assert cs.box_busy_pct(_row(cores=0, cpu_pct=None)) is None
    assert cs.box_busy_pct(_row(load5=None, cores=None)) is None
    assert cs.box_busy_pct(None) is None


def test_box_busy_pct_local_measured_cpu_outranks_load_over_cores() -> None:
    assert cs.box_busy_pct(_row(local=True, cpu_pct=12.0)) == 12.0
    assert cs.box_busy_pct(_row(cpu_pct=12.0)) == 380.0
    assert cs.box_busy_pct(_row(local=True, cpu_pct=None)) == 380.0


def _advance(state, row, ticks=3, **kw):
    return cs.advance_boxes(state, [row], 90.0, ticks, **kw)


def test_advance_boxes_fires_once_on_the_nth_distinct_sample_then_rearms() -> None:
    state, fired = None, []
    for i, load in enumerate((38, 38, 38, 38, 1, 38, 38, 38)):
        state, f = _advance(state, _row(sampled_at=1000.0 + 60 * i, load5=load))
        fired.append([r["box_id"] for r in f])
    assert fired == [[], [], ["mini"], [], [], [], [], ["mini"]]


def test_advance_boxes_fired_row_carries_the_measured_busy() -> None:
    state, _ = _advance(None, _row(sampled_at=1000.0))
    state, _ = _advance(state, _row(sampled_at=1060.0))
    _, fired = _advance(state, _row(sampled_at=1120.0))
    assert fired[0]["busy"] == 380.0 and fired[0]["load5"] == 38.0


def test_advance_boxes_a_repeated_or_older_sample_does_not_advance() -> None:
    state, _ = _advance(None, _row(sampled_at=1000.0))
    again, fired = _advance(state, _row(sampled_at=1000.0))
    assert again == state and fired == []
    older, _ = _advance(state, _row(sampled_at=900.0))
    assert older == state


def test_advance_boxes_a_burst_under_the_min_gap_holds() -> None:
    state, _ = _advance(None, _row(sampled_at=1000.0))
    held, fired = _advance(state, _row(sampled_at=1000.0 + cs.MIN_SAMPLE_GAP_S - 1))
    assert held == state and fired == []
    counted, _ = _advance(state, _row(sampled_at=1000.0 + cs.MIN_SAMPLE_GAP_S))
    assert counted["mini"]["count"] == 2
    rearmed, _ = _advance(state, _row(sampled_at=1001.0, load5=1))
    assert rearmed["mini"] == {"count": 0, "sampled_at": 1001.0}


def test_advance_boxes_stale_or_unmeasured_holds_and_never_fires() -> None:
    state, _ = _advance(None, _row(sampled_at=1000.0))
    for bad in (_row(sampled_at=1100.0, stale=True), _row(sampled_at=1100.0, load5=None, cpu_pct=None),
                _row(sampled_at=None)):
        held, fired = _advance(state, bad, ticks=2)
        assert held == state and fired == []


def test_advance_boxes_a_gap_over_max_restarts_the_streak() -> None:
    state, _ = _advance(None, _row(sampled_at=1000.0), ticks=2)
    restarted, fired = _advance(state, _row(sampled_at=1000.0 + 601), ticks=2)
    assert restarted["mini"]["count"] == 1 and fired == []
    kept, fired = _advance(state, _row(sampled_at=1000.0 + 601), ticks=2, max_gap_s=700)
    assert kept["mini"]["count"] == 2 and len(fired) == 1


def test_advance_boxes_keys_by_box_drops_absent_and_survives_json() -> None:
    import json

    rows = [_row("a", 1000.0), _row("b", 1000.0, load5=1)]
    state, _ = cs.advance_boxes(None, rows, 90.0, 3)
    assert state["a"]["count"] == 1 and state["b"]["count"] == 0
    state = json.loads(json.dumps(state))
    state, _ = cs.advance_boxes(state, [_row("a", 1060.0)], 90.0, 3)
    assert list(state) == ["a"] and state["a"]["count"] == 2


def test_advance_boxes_a_malformed_or_old_load_state_is_the_initial_state() -> None:
    for bad in (None, "x", {"count": 2}, {"mini": 5}, {"mini": {"count": "x", "sampled_at": "y"}}, {"mini": {"count": -1}}):
        state, fired = _advance(bad, _row(sampled_at=1000.0))
        assert state == {"mini": {"count": 1, "sampled_at": 1000.0}} and fired == []


def test_orphan_requires_dead_parent_age_and_cpu() -> None:
    by_pid = {}  # parent 5 absent, no primitives: death confirmed
    assert cs.is_cpu_orphan(_orphan(), by_pid, None, NOW, 95)
    assert not cs.is_cpu_orphan(_orphan(age_s=60), by_pid, None, NOW, 95)  # young
    assert not cs.is_cpu_orphan(_orphan(), by_pid, None, NOW, 10)  # not CPU-bound
    assert not cs.is_cpu_orphan(_orphan(), by_pid, None, NOW, None)  # no sample
    live = {5: SimpleNamespace(pid=5, ppid=1, ctime=NOW - 9000 * PER_S, name="shell")}
    assert not cs.is_cpu_orphan(_orphan(), live, None, NOW, 95)  # live parent
    assert not cs.is_cpu_orphan(SimpleNamespace(pid=1, ppid=5, ctime=0), by_pid, None, NOW, 95)


def test_orphan_has_no_name_restriction_and_never_raises() -> None:
    assert cs.is_cpu_orphan(_orphan(name="whatever"), {}, None, NOW, 95)
    assert cs.is_cpu_orphan(None, {}, None, NOW, 95) is False


def test_thresholds_defaults_and_overrides() -> None:
    d = cs.thresholds({})
    assert (d["busy_pct"], d["ticks"], d["proc_core_pct"]) == (90.0, 3, 80.0)
    assert d["protected"] == cs.DEFAULT_PROTECTED
    t = cs.thresholds({
        "box.saturation_busy_pct": "85", "box.saturation_ticks": "5",
        "box.saturation_proc_core_pct": "garbage", "box.saturation_protected": "Foo, bar",
    })
    assert (t["busy_pct"], t["ticks"], t["proc_core_pct"]) == (85.0, 5, 80.0)
    assert t["protected"] == ("foo", "bar")
