"""Tests for group_em/fleet_balance: idle-box dwell decision over fleet live snapshot rows."""

from __future__ import annotations

import pytest

from coordinator_core.group_em import fleet_balance as fb

pytestmark = pytest.mark.complete

NOW = 100_000.0


def _row(box, state="ok", cpu_pct=90.0, gpu_util=None, age=5.0, **extra):
    row = {"box": box, "state": state, "sampled_at": NOW - age, "cores": 16, "cpu_pct": cpu_pct}
    if gpu_util is not None:
        row["gpus"] = [{"index": 0, "util_pct": gpu_util}]
        row["gpu_util_pct"] = gpu_util
    row.update(extra)
    return row


def test_dwell_carry_fires_at_16_min_not_at_14() -> None:
    rows = [_row("a", cpu_pct=5.0), _row("b", cpu_pct=95.0)]
    short, d1 = fb.scan(rows, {}, {}, {"a": NOW - 14 * 60}, NOW)
    assert short == [] and d1 == {"a": NOW - 14 * 60}
    alerts, d2 = fb.scan(rows, {}, {}, {"a": NOW - 16 * 60}, NOW)
    assert alerts == [{"idle_box": "a", "idle_s": 960.0, "busy_boxes": ["b"]}]
    assert d2 == {"a": NOW - 16 * 60}


def test_first_sight_starts_the_clock_and_a_busy_box_drops_it() -> None:
    _, d = fb.scan([_row("a", cpu_pct=5.0), _row("b")], {}, {}, {}, NOW)
    assert d == {"a": NOW}
    _, d = fb.scan([_row("a", cpu_pct=70.0), _row("b")], {}, {}, {"a": NOW - 2000}, NOW)
    assert d == {}


def test_no_other_work_is_silent() -> None:
    rows = [_row("a", cpu_pct=5.0), _row("b", cpu_pct=60.0)]
    assert fb.scan(rows, {}, {}, {"a": NOW - 2000}, NOW)[0] == []


def test_wait_or_grant_row_on_another_box_is_work() -> None:
    rows = [_row("a", cpu_pct=5.0), _row("b", cpu_pct=60.0)]
    for waits, grants in (({"b": [{"run": "r"}]}, {}), ({}, {"b": [{"job_type": "x"}]})):
        alerts, _ = fb.scan(rows, waits, grants, {"a": NOW - 2000}, NOW)
        assert [a["idle_box"] for a in alerts] == ["a"]
    assert fb.scan(rows, {"a": [{"run": "r"}]}, {}, {"a": NOW - 2000}, NOW)[0] == []


def test_half_cores_rule_boundary() -> None:
    assert fb.is_idle(_row("a", cpu_pct=50.0), NOW)
    assert not fb.is_idle(_row("a", cpu_pct=50.1), NOW)
    assert fb.is_idle(_row("a", cpu_pct=None, load5=8.0), NOW)
    assert not fb.is_idle(_row("a", cpu_pct=None, load5=9.0), NOW)
    assert not fb.is_idle(_row("a", cpu_pct=None), NOW)


def test_gpu_rule_boundary_overrides_busy_cpu() -> None:
    assert fb.is_idle(_row("a", cpu_pct=95.0, gpu_util=9.9), NOW)
    assert not fb.is_idle(_row("a", cpu_pct=95.0, gpu_util=10.0), NOW)


def test_p_core_rule_ignores_free_e_cores() -> None:
    hetero = {"cores_by_class": {"p": 8, "e": 16}}
    busy_p = _row("a", cpu_pct=10.0, free_cores_by_class={"p": 3, "e": 16}, **hetero)
    assert not fb.is_idle(busy_p, NOW)
    half_p = _row("a", cpu_pct=90.0, free_cores_by_class={"p": 4, "e": 0}, **hetero)
    assert fb.is_idle(half_p, NOW)
    no_total = _row("a", cpu_pct=10.0, free_cores_by_class={"p": 8, "e": 16})
    assert not fb.is_idle(no_total, NOW)
    assert fb.is_idle({**busy_p, "gpus": [{"util_pct": 1.0}]}, NOW)
    unmeasured = _row("a", cpu_pct=10.0, **hetero)
    assert not fb.is_idle(unmeasured, NOW)


def test_load_80_is_work_and_79_is_not() -> None:
    assert fb.has_work(_row("b", cpu_pct=80.0), None, None, NOW)
    assert not fb.has_work(_row("b", cpu_pct=79.9), None, None, NOW)


@pytest.mark.parametrize("state", ["stale", "unreachable", "timed_out", "error", "busy"])
def test_non_ok_row_is_never_idle_and_never_work(state) -> None:
    row = _row("a", state=state, cpu_pct=1.0, gpu_util=0.0)
    assert not fb.is_idle(row, NOW)
    assert not fb.has_work({**row, "cpu_pct": 99.0}, None, None, NOW)


def test_old_sample_is_stale() -> None:
    old = _row("a", cpu_pct=1.0, age=fb.FRESH_S + 1)
    assert not fb.is_idle(old, NOW)
    assert not fb.has_work({**old, "cpu_pct": 99.0}, None, None, NOW)
    assert not fb.is_idle({"box": "a", "state": "ok", "cpu_pct": 1.0}, NOW)
    assert fb.is_idle({"box": "a", "state": "ok", "cpu_pct": 1.0, "age_s": 3.0}, NOW)


def test_stale_idle_row_never_alerts_and_duplicate_box_counts_once() -> None:
    rows = [_row("a", state="unreachable", cpu_pct=1.0), _row("b", cpu_pct=95.0)]
    assert fb.scan(rows, {}, {}, {"a": NOW - 2000}, NOW) == ([], {})
    dup = [_row("a", cpu_pct=5.0), _row("a", cpu_pct=5.0), _row("b", cpu_pct=95.0)]
    alerts, _ = fb.scan(dup, {}, {}, {"a": NOW - 2000}, NOW)
    assert len(alerts) == 1


def test_two_rows_for_one_host_never_name_it_idle_with_itself_busy() -> None:
    local = _row("local", cpu_pct=5.0, alias="machine-a")
    twin = _row("Machine-a-LAN", cpu_pct=95.0, alias="machine-a")
    alerts, dwell = fb.scan([local, twin], {}, {}, {"local": NOW - 2000}, NOW)
    assert alerts == [] and dwell == {"local": NOW - 2000}
    by_host = fb.scan([_row("a", cpu_pct=5.0, host="Box-1"), _row("b", cpu_pct=95.0, aliases=["box-1.local"])],
                      {}, {}, {"a": NOW - 2000}, NOW)
    assert by_host[0] == []
    assert fb.scan([local, _row("far", cpu_pct=95.0, alias="gipsy")], {}, {}, {"local": NOW - 2000}, NOW)[0]


def test_a_wait_or_grant_under_the_twin_id_counts_for_the_collapsed_box() -> None:
    rows = [_row("a", cpu_pct=5.0, alias="x"), _row("b", cpu_pct=5.0, alias="x"), _row("c", cpu_pct=5.0)]
    alerts, _ = fb.scan(rows, {}, {"b": [{"job_type": "j"}]}, {"c": NOW - 2000}, NOW)
    assert alerts == [{"idle_box": "c", "idle_s": 2000.0, "busy_boxes": ["a"]}]


def test_live_sessions_or_engine_runs_make_a_box_not_idle_and_busy() -> None:
    assert not fb.is_idle(_row("a", cpu_pct=1.0, sessions=2), NOW)
    assert not fb.is_idle(_row("a", cpu_pct=1.0, jobs=[{"run": "r"}]), NOW)
    assert fb.is_idle(_row("a", cpu_pct=1.0, sessions=0, jobs=[]), NOW)
    assert fb.has_work(_row("b", cpu_pct=1.0, sessions=1), None, None, NOW)
    assert fb.has_work(_row("b", cpu_pct=1.0, jobs=[{"run": "r"}]), None, None, NOW)
    assert not fb.has_work(_row("b", cpu_pct=1.0, sessions=0, jobs=[]), None, None, NOW)
    assert not fb.has_work(_row("b", state="stale", cpu_pct=1.0, sessions=3), None, None, NOW)


def test_a_box_with_live_runs_is_not_alerted_idle_and_is_work_for_a_far_idle_box() -> None:
    rows = [_row("a", cpu_pct=5.0, sessions=4), _row("b", cpu_pct=5.0)]
    alerts, dwell = fb.scan(rows, {}, {}, {"a": NOW - 2000, "b": NOW - 2000}, NOW)
    assert alerts == [{"idle_box": "b", "idle_s": 2000.0, "busy_boxes": ["a"]}]
    assert "a" not in dwell


def test_never_raises_on_garbage() -> None:
    assert fb.scan(None, None, None, None, NOW) == ([], {})
    assert fb.scan([1, {"box": 3}, None], {"a": 5}, [], {"a": "x"}, NOW) == ([], {})
    assert fb.is_idle(None) is False and fb.has_work(None, 1, 2) is False
    assert fb.scan([_row("a", cpu_pct=5.0)], {}, {}, {"a": object()}, NOW)[0] == []
    assert fb.scan_measured(None, None, None, None, NOW, seen=None) == ([], {}, [], {})
    assert fb.scan_measured([1, {"box": 3}, None], {"a": 5}, [], {"a": "x"}, NOW, seen={"a": "y"})[0] == []
    assert fb.scan_measured([_row("a", cpu_pct=5.0)], {}, {}, {"a": object()}, NOW, seen={"a": object()})[0] == []


def test_a_dwell_epoch_spanning_a_tick_gap_restarts_and_reads_unmeasured() -> None:
    rows = [_row("a", cpu_pct=5.0), _row("b", cpu_pct=95.0)]
    seen = {"a": NOW - fb.TICK_GAP_S - 1}
    alerts, dwell, unmeasured, out_seen = fb.scan_measured(rows, {}, {}, {"a": NOW - 86_000}, NOW, seen=seen)
    assert alerts == [] and dwell == {"a": NOW} and unmeasured == ["a"] and out_seen == {"a": NOW}


def test_a_dwell_epoch_with_a_recent_observation_still_alerts() -> None:
    rows = [_row("a", cpu_pct=5.0), _row("b", cpu_pct=95.0)]
    alerts, dwell, unmeasured, _ = fb.scan_measured(
        rows, {}, {}, {"a": NOW - 16 * 60}, NOW, seen={"a": NOW - 23 * 60}
    )
    assert [a["idle_box"] for a in alerts] == ["a"] and unmeasured == [] and dwell == {"a": NOW - 16 * 60}


def test_a_prior_dwell_box_with_a_stale_row_reads_unmeasured_and_never_alerts() -> None:
    rows = [_row("a", cpu_pct=5.0, age=fb.FRESH_S + 1), _row("b", cpu_pct=95.0)]
    alerts, dwell, unmeasured, _ = fb.scan_measured(rows, {}, {}, {"a": NOW - 86_000}, NOW, seen={"a": NOW - 60})
    assert alerts == [] and dwell == {} and unmeasured == ["a"]


def test_a_prior_dwell_box_that_turned_busy_is_measured_not_unmeasured() -> None:
    rows = [_row("a", cpu_pct=70.0), _row("b", cpu_pct=95.0)]
    _, dwell, unmeasured, _ = fb.scan_measured(rows, {}, {}, {"a": NOW - 2000}, NOW, seen={"a": NOW - 60})
    assert dwell == {} and unmeasured == []


def _gipsy(**extra):
    gpus = [{"index": 0, "util_pct": 3.0, "vram_used_mib": 4449}]
    return _row("a", cpu_pct=5.0, gpu_util=3.0, gpus=gpus, **extra)


def test_a_booking_on_the_box_means_it_is_not_idle() -> None:
    row = _row("a", cpu_pct=5.0, gpu_util=3.0)
    assert fb.is_idle(row, NOW)
    assert not fb.is_idle(row, NOW, [{"job_type": "x"}])
    rows = [row, _row("b", cpu_pct=95.0)]
    alerts, dwell = fb.scan(rows, {}, {"a": [{"job_type": "x"}]}, {"a": NOW - 2000}, NOW)
    assert alerts == [] and "a" not in dwell


def test_vram_held_by_a_live_process_means_not_idle_whatever_the_util() -> None:
    assert not fb.is_idle(_gipsy(), NOW)
    rows = [_gipsy(), _row("b", cpu_pct=95.0)]
    alerts, dwell = fb.scan(rows, {}, {}, {"a": NOW - 2000}, NOW)
    assert alerts == [] and "a" not in dwell


def test_a_box_with_no_booking_and_no_vram_still_goes_idle() -> None:
    low = _row("a", cpu_pct=5.0, gpus=[{"index": 0, "util_pct": 3.0, "vram_used_mib": 300}])
    assert fb.is_idle(low, NOW, [])
    unified = _row("a", cpu_pct=5.0, gpus=[{"index": 0, "util_pct": 3.0, "vram_used_mib": 9000, "unified": True}])
    assert fb.is_idle(unified, NOW)
    alerts, _ = fb.scan([low, _row("b", cpu_pct=95.0)], {}, {}, {"a": NOW - 2000}, NOW)
    assert [a["idle_box"] for a in alerts] == ["a"]


_GIPSY_WORKER = {"pid": 3557737, "pcpu": 128.0, "session": "?", "tree_age_s": 3220}


def _gipsy_gap_alerts(row):
    peer = _row("b", cpu_pct=95.0)
    alerts, dwell, _, _ = fb.scan_measured([row, peer], {}, {}, {"a": NOW - 3100}, NOW, seen={"a": NOW - 60})
    return alerts, dwell


def test_gipsy_a_row_with_only_top_level_vram_is_not_idle() -> None:
    row = _row("a", cpu_pct=5.0, gpu_util=0.0, vram_used_mib=4320)
    alerts, dwell = _gipsy_gap_alerts(row)
    assert alerts == [] and "a" not in dwell


def test_gipsy_b_worker_sample_with_no_gpu_vram_and_a_hot_old_tree_is_not_idle() -> None:
    row = _row("a", cpu_pct=5.0, gpu_util=0.0, top_cpu=[dict(_GIPSY_WORKER)])
    assert not fb.is_idle(row, NOW)
    alerts, dwell = _gipsy_gap_alerts(row)
    assert alerts == [] and "a" not in dwell


def test_gipsy_c_worker_sample_holding_4320_mib_at_zero_util_is_not_idle() -> None:
    row = _row(
        "a", cpu_pct=5.0, gpu_util=0.0, top_cpu=[dict(_GIPSY_WORKER)],
        gpus=[{"index": 0, "util_pct": 0.0, "vram_used_mib": 4320}],
    )
    assert not fb.is_idle(row, NOW)
    alerts, dwell = _gipsy_gap_alerts(row)
    assert alerts == [] and "a" not in dwell


def test_long_lived_unattributed_process_counts_as_work_above_the_daemon_floor() -> None:
    quiet = {"pid": 1, "pcpu": 0.4, "session": "?", "tree_age_s": 9900}
    assert fb.has_work(_row("a", cpu_pct=1.0, top_cpu=[quiet]), None, None, NOW)
    young = {**quiet, "tree_age_s": 100}
    assert not fb.has_work(_row("a", cpu_pct=1.0, top_cpu=[young]), None, None, NOW)
    attributed = {**quiet, "session": "abc"}
    assert not fb.has_work(_row("a", cpu_pct=1.0, top_cpu=[attributed]), None, None, NOW)
    no_age = {"pid": 1, "pcpu": 0.0, "session": "?"}
    assert not fb.has_work(_row("a", cpu_pct=1.0, top_cpu=[no_age]), None, None, NOW)
    assert not fb.has_work(_row("a", state="stale", cpu_pct=1.0, top_cpu=[quiet]), None, None, NOW)
    daemon = {**quiet, "pcpu": 0.0}
    assert not fb.has_work(_row("a", cpu_pct=1.0, top_cpu=[daemon]), None, None, NOW)
    assert fb.is_idle(_row("a", cpu_pct=1.0, gpu_util=0.0, top_cpu=[daemon]), NOW)


def test_long_lived_system_daemon_is_not_work_and_a_python_batch_job_is() -> None:
    daemon = {"pid": 1, "comm": "/System/Library/Frameworks/CoreServices.framework/Support/fseventsd",
              "pcpu": 11.8, "session": "?", "tree_age_s": 9900}
    quiet = _row("a", cpu_pct=5.0, gpu_util=0.0, top_cpu=[daemon])
    assert fb.is_idle(quiet, NOW) and not fb.has_work(quiet, None, None, NOW)
    batch = {**daemon, "comm": "python3.13", "pcpu": 0.4}
    both = _row("a", cpu_pct=5.0, gpu_util=0.0, top_cpu=[daemon, batch])
    assert fb.has_work(both, None, None, NOW) and not fb.is_idle(both, NOW)
    assert not fb.is_system_daemon(None) and not fb.is_system_daemon("/usr/bin/python3")


def test_dot_slash_system_path_is_a_daemon_and_a_long_lived_tree_without_comm_is_work() -> None:
    assert fb.is_system_daemon("/System/./Library/CoreServices/fseventsd")
    nameless = {"pid": 1, "pcpu": 0.4, "session": "?", "tree_age_s": 9900}
    assert fb.has_work(_row("a", cpu_pct=5.0, gpu_util=0.0, top_cpu=[nameless]), None, None, NOW)


def test_long_lived_cold_row_is_in_busy_boxes_of_scan_measured() -> None:
    cold = {"pid": 1, "pcpu": 0.4, "session": "?", "tree_age_s": 3220}
    rows = [_row("a", cpu_pct=5.0, gpu_util=0.0), _row("b", cpu_pct=5.0, gpu_util=0.0, top_cpu=[cold])]
    alerts, _, _, _ = fb.scan_measured(rows, {}, {}, {"a": NOW - 3100}, NOW, seen={"a": NOW - 60})
    assert alerts == [{"idle_box": "a", "idle_s": 3100.0, "busy_boxes": ["b"]}]
    resting = [rows[0], _row("b", cpu_pct=5.0, gpu_util=0.0, top_cpu=[{**cold, "pcpu": 0.0}])]
    assert fb.scan_measured(resting, {}, {}, {"a": NOW - 3100}, NOW, seen={"a": NOW - 60})[0] == []


def test_long_lived_cold_between_batches_sample_is_working_and_not_idle_but_a_young_tree_stays_idle() -> None:
    cold = {"pid": 1, "pcpu": 0.4, "session": "?", "tree_age_s": 3220}
    row = _row("a", cpu_pct=5.0, gpu_util=0.0, top_cpu=[cold])
    assert fb.has_work(row, None, None, NOW) and not fb.is_idle(row, NOW)
    young = _row("a", cpu_pct=5.0, gpu_util=0.0, top_cpu=[{**cold, "tree_age_s": 100}])
    assert fb.is_idle(young, NOW) and not fb.has_work(young, None, None, NOW)
    attributed = _row("a", cpu_pct=5.0, gpu_util=0.0, top_cpu=[{**cold, "session": "abc"}])
    assert fb.is_idle(attributed, NOW) and not fb.has_work(attributed, None, None, NOW)


def test_gipsy_gap_worker_gap_sequence_resets_the_dwell_at_the_worker_sample() -> None:
    gap = _row("a", cpu_pct=5.0, gpu_util=0.0, gpus=[{"index": 0, "util_pct": 0.0, "vram_used_mib": 0}])
    worker = _row("a", cpu_pct=5.0, gpu_util=0.0, gpus=[{"index": 0, "util_pct": 0.0, "vram_used_mib": 4320}])
    peer = _row("b", cpu_pct=95.0)
    alerts, dwell, _, seen = fb.scan_measured([gap, peer], {}, {}, {"a": NOW - 3100}, NOW, seen={"a": NOW - 60})
    assert [a["idle_box"] for a in alerts] == ["a"]
    alerts, dwell, _, seen = fb.scan_measured([worker, peer], {}, {}, dwell, NOW + 30, seen=seen)
    assert alerts == [] and dwell == {}
    alerts, dwell, _, _ = fb.scan_measured([gap, peer], {}, {}, dwell, NOW + 60, seen=seen)
    assert alerts == [] and dwell == {"a": NOW + 60}


def test_long_lived_pcpu_floor_boundary() -> None:
    at = {"pid": 1, "pcpu": fb.LONG_LIVED_MIN_PCPU, "session": "?", "tree_age_s": 9900}
    below = {**at, "pcpu": fb.LONG_LIVED_MIN_PCPU - 0.01}
    assert fb.has_work(_row("a", cpu_pct=1.0, top_cpu=[at]), None, None, NOW)
    assert not fb.has_work(_row("a", cpu_pct=1.0, top_cpu=[below]), None, None, NOW)


def test_linux_basename_daemons_are_system_but_user_work_is_not() -> None:
    assert fb.is_system_daemon("systemd") and fb.is_system_daemon("systemd-journald") and fb.is_system_daemon("sshd")
    assert not fb.is_system_daemon("python3") and not fb.is_system_daemon("/home/u/systemd")
    sysd = {"pid": 1, "pcpu": 0.5, "session": "?", "tree_age_s": 9900, "comm": "systemd-journald"}
    user = {**sysd, "comm": "python3"}
    assert not fb.has_work(_row("a", cpu_pct=1.0, top_cpu=[sysd]), None, None, NOW)
    assert fb.has_work(_row("a", cpu_pct=1.0, top_cpu=[user]), None, None, NOW)


def test_an_unlisted_long_lived_user_process_counts_as_work() -> None:
    tmux = {"pid": 1, "comm": "tmux", "pcpu": 0.2, "session": "?", "tree_age_s": 9900}
    assert fb.has_work(_row("a", cpu_pct=1.0, top_cpu=[tmux]), None, None, NOW)
