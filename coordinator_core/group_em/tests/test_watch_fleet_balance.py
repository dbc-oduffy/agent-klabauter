"""The watch tick's fleet idle-balance check and the held loop's off-tick fleet refresh."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.group_em import capacity_admit, capacity_record, fleet_live, watch
from coordinator_core.group_em.atomic_record import holder_lock

pytestmark = pytest.mark.complete

NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(watch, "_fleet_thread", None)
    return home


def _row(box: str, alias: str, cpu: float, **extra: object) -> dict:
    return {"box": box, "alias": alias, "state": "ok", "sampled_at": NOW - 5, "cores": 8, "cpu_pct": cpu, **extra}


def _seed(rows: list) -> None:
    fleet_live.write_live_snapshot(rows, NOW - 5)


def _stamp_local(load_pct: float) -> None:
    assert capacity_record.stamp({"cores_logical": 8, "load_pct": load_pct, "ram_avail_mb": 9000}, now=NOW)


def _rec(dwell: dict) -> dict:
    return {"dwell": dwell, "emitted": {}, "seen": {b: NOW - 60 for b in dwell}}


def _tick(prior: dict, emitted: list) -> dict:
    return watch._balance_tick("repo", emitted.append, prior, now=NOW)


def test_idle_box_with_work_elsewhere_emits_after_the_dwell() -> None:
    _seed([_row("local", "machine-a", 5.0), _row("far-1", "gipsy", 95.0)])
    _stamp_local(5.0)
    out: list = []
    dwell = _tick(_rec({"local": NOW - 16 * 60}), out)
    assert out == ["IDLE-BOX machine-a idle 16m while work on gipsy -- route via groupem.fleet_book"]
    assert dwell["dwell"] == {"local": NOW - 16 * 60}


def test_dwell_under_fifteen_minutes_is_silent_and_carried() -> None:
    _seed([_row("local", "machine-a", 5.0), _row("far-1", "gipsy", 95.0)])
    _stamp_local(5.0)
    out: list = []
    dwell = _tick(_rec({"local": NOW - 14 * 60}), out)
    assert out == []
    assert dwell["dwell"] == {"local": NOW - 14 * 60}


def test_first_sight_starts_the_clock_at_now() -> None:
    _seed([_row("local", "machine-a", 5.0), _row("far-1", "gipsy", 95.0)])
    _stamp_local(5.0)
    out: list = []
    assert _tick({}, out)["dwell"] == {"local": NOW}
    assert out == []


def test_no_work_anywhere_is_silent() -> None:
    _seed([_row("local", "machine-a", 5.0), _row("far-1", "gipsy", 20.0)])
    _stamp_local(5.0)
    out: list = []
    _tick(_rec({"local": NOW - 3600, "far-1": NOW - 3600}), out)
    assert out == []


def test_a_held_grant_on_a_far_box_counts_as_work() -> None:
    _seed([_row("local", "machine-a", 5.0), _row("far-1", "gipsy", 20.0)])
    _stamp_local(5.0)
    grants = capacity_admit.grants_path()
    grants.parent.mkdir(parents=True, exist_ok=True)
    grants.write_text(
        json.dumps({"run": "r1", "box_id": "far-1", "granted_at": NOW - 10, "ttl_s": 600}) + "\n",
        encoding="utf-8",
    )
    out: list = []
    _tick(_rec({"local": NOW - 20 * 60}), out)
    assert len(out) == 1 and "IDLE-BOX machine-a" in out[0] and "work on gipsy" in out[0]


def test_a_wait_on_this_box_is_work_for_the_far_idle_box() -> None:
    _seed([_row("local", "machine-a", 20.0), _row("far-1", "gipsy", 5.0)])
    _stamp_local(20.0)
    waits = capacity_admit.waits_path()
    waits.parent.mkdir(parents=True, exist_ok=True)
    waits.write_text(json.dumps({"run": "w1", "since": NOW - 30, "seen_at": NOW - 5}) + "\n", encoding="utf-8")
    out: list = []
    _tick(_rec({"far-1": NOW - 20 * 60}), out)
    assert out == ["IDLE-BOX gipsy idle 20m while work on machine-a -- route via groupem.fleet_book"]


def test_a_stale_far_row_is_never_idle_and_its_load_is_never_work() -> None:
    stale = _row("far-1", "gipsy", 5.0, sampled_at=NOW - 3600)
    fleet_live.write_live_snapshot([_row("local", "machine-a", 95.0), stale], NOW - 5)
    _stamp_local(95.0)
    out: list = []
    dwell = _tick(_rec({"far-1": NOW - 3600}), out)
    assert [line.split(" idle state")[0] for line in out] == ["UNMEASURED gipsy"] and "far-1" not in dwell


def test_the_fresh_capacity_record_overrides_a_snapshot_row_that_read_busy() -> None:
    _seed([_row("local", "machine-a", 95.0, sampled_at=NOW - 200), _row("far-1", "gipsy", 95.0)])
    _stamp_local(5.0)
    out: list = []
    _tick(_rec({"local": NOW - 16 * 60}), out)
    assert len(out) == 1 and out[0].startswith("IDLE-BOX machine-a idle 16m")


def test_stale_heterogeneous_local_row_is_not_overlaid_with_a_fresh_load() -> None:
    hetero = _row(
        "local", "machine-a", 5.0, sampled_at=NOW - 1000,
        cores_by_class={"p": 8, "e": 16}, free_cores_by_class={"p": 0, "e": 16},
    )
    _seed([hetero, _row("far-1", "gipsy", 95.0)])
    _stamp_local(5.0)
    out: list = []
    assert _tick(_rec({"local": NOW - 3600}), out)["dwell"] == {}
    assert [line.split(" idle state")[0] for line in out] == ["UNMEASURED machine-a"]


def test_heterogeneous_row_with_busy_p_cores_is_not_idle_even_when_e_cores_are_free() -> None:
    hetero = _row(
        "local", "machine-a", 5.0,
        cores_by_class={"p": 8, "e": 16}, free_cores_by_class={"p": 1, "e": 16},
    )
    _seed([hetero, _row("far-1", "gipsy", 95.0)])
    _stamp_local(5.0)
    out: list = []
    assert _tick(_rec({"local": NOW - 3600}), out)["dwell"] == {}
    assert out == []


def test_balance_tick_never_raises_and_returns_the_prior_dwell(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(now: float) -> tuple:
        raise RuntimeError("snapshot")

    monkeypatch.setattr(watch, "_balance_rows", _boom)
    assert watch._balance_tick("repo", lambda line: None, {"local": 5.0, "bad": "x"}, now=NOW) == {
        "dwell": {"local": 5.0},
        "emitted": {},
    }
    assert watch._balance_tick("repo", lambda line: None, None, now=NOW) == {"dwell": {}, "emitted": {}}


def test_one_host_under_two_ids_never_emits_idle_box_naming_itself() -> None:
    _seed([_row("local", "machine-a", 5.0), _row("machine-a-lan", "machine-a", 95.0)])
    _stamp_local(5.0)
    out: list = []
    _tick(_rec({"local": NOW - 3600}), out)
    assert out == []


def test_a_local_engine_run_in_the_capacity_record_is_work_for_a_far_idle_box() -> None:
    _seed([_row("local", "machine-a", 5.0), _row("far-1", "gipsy", 5.0)])
    assert capacity_record.stamp(
        {"cores_logical": 8, "load_pct": 5.0, "ram_avail_mb": 9000, "jobs": [{"run": "r1", "job_type": "x"}]},
        now=NOW,
    )
    out: list = []
    dwell = _tick(_rec({"local": NOW - 3600, "far-1": NOW - 3600}), out)
    assert out == ["IDLE-BOX gipsy idle 60m while work on machine-a -- route via groupem.fleet_book"]
    assert "local" not in dwell["dwell"]


def test_a_far_row_with_live_sessions_is_not_idle() -> None:
    _seed([_row("local", "machine-a", 5.0), _row("far-1", "gipsy", 5.0, sessions=3)])
    _stamp_local(5.0)
    out: list = []
    dwell = _tick(_rec({"local": NOW - 3600, "far-1": NOW - 3600}), out)
    assert out == ["IDLE-BOX machine-a idle 60m while work on gipsy -- route via groupem.fleet_book"]
    assert "far-1" not in dwell["dwell"]


def test_missing_snapshot_and_record_is_silent() -> None:
    out: list = []
    assert _tick({}, out) == {"dwell": {}, "emitted": {}}
    assert out == []


def test_save_prev_parked_persists_the_balance_key(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    repo = str(tmp_path / "repo")
    assert watch.save_prev_parked(repo, {}, balance={"local": 12.5})
    assert watch._load_prev_record(repo)["balance"] == {"local": 12.5}
    assert watch.save_prev_parked(repo, {})
    assert "balance" not in watch._load_prev_record(repo)


def test_tick_once_runs_the_balance_check_and_carries_its_dwell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "repo").mkdir()
    repo = str(tmp_path / "repo")
    seen: list = []

    def _fake(repo_root: str, emit: object, prior: object, now: float | None = None) -> dict:
        seen.append(prior)
        return {"dwell": {"local": 42.0}, "emitted": {}}

    monkeypatch.setattr(watch.read_pass, "box_wide_sessions", lambda *a, **k: [])
    monkeypatch.setattr(watch.remote_roster, "publish_due", lambda *a, **k: None)
    monkeypatch.setattr(watch, "poll_once", lambda *a, **k: ({}, [], {}, None))
    for name in ("_saturation_tick", "_memory_tick", "_stdin_python_tick"):
        monkeypatch.setattr(watch, name, lambda *a, **k: None)
    monkeypatch.setattr(watch, "_process_census", lambda: None)
    monkeypatch.setattr(watch, "_held_runs_tick", lambda *a, **k: None)
    monkeypatch.setattr(watch, "capacity_tick", lambda: True)
    monkeypatch.setattr(watch, "link_tick", lambda *a, **k: {})
    monkeypatch.setattr(watch, "_stamp_box_heartbeat", lambda: None)
    monkeypatch.setattr(watch, "_prune_spool", lambda *a, **k: None)
    monkeypatch.setattr(watch.watch_heartbeat, "stamp", lambda *a, **k: None)
    monkeypatch.setattr(watch, "_balance_tick", _fake)

    assert watch.tick_once(repo, caller_session_id="s", stream=open(tmp_path / "o.txt", "w")) == 0
    assert watch.tick_once(repo, caller_session_id="s", stream=open(tmp_path / "o.txt", "w")) == 0
    assert seen == [None, {"dwell": {"local": 42.0}, "emitted": {}}]
    assert watch._load_prev_record(repo)["balance"] == {"dwell": {"local": 42.0}, "emitted": {}}


def _gather_spy(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.setattr(fleet_live, "gather", lambda *a, **k: calls.append(time.time()) or [])
    return calls


def test_kick_fleet_refresh_gathers_off_thread_when_the_snapshot_is_old(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gather_spy(monkeypatch)
    thread = watch.kick_fleet_refresh()
    assert thread is not None
    thread.join(5)
    assert len(calls) == 1


def test_kick_fleet_refresh_skips_a_fresh_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gather_spy(monkeypatch)
    fleet_live.write_live_snapshot([{"box": "local", "alias": "a", "state": "ok", "sampled_at": time.time()}],
                                   time.time())
    assert watch.kick_fleet_refresh() is None
    assert calls == []


def test_kick_fleet_refresh_skips_when_another_watcher_holds_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gather_spy(monkeypatch)
    lock_base = fleet_live.live_snapshot_path().with_name("fleet-refresh")
    with holder_lock(lock_base, timeout=1.0):
        thread = watch.kick_fleet_refresh()
        assert thread is not None
        thread.join(5)
    assert calls == []


def test_kick_fleet_refresh_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch, "_fleet_snapshot_due", lambda now=None: (_ for _ in ()).throw(RuntimeError("x")))
    assert watch.kick_fleet_refresh() is None


def test_held_loops_kick_the_fleet_refresh_and_tick_once_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    assert "_await_fleet_refresh()" in inspect.getsource(watch.until_event)
    assert "kick_fleet_refresh()" in inspect.getsource(watch._await_fleet_refresh)
    assert "kick_fleet_refresh()" in inspect.getsource(watch.main)
    assert "kick_fleet_refresh" not in inspect.getsource(watch.tick_once)


def _run_ticks(offsets_min: list, prior: object = None) -> tuple[list, dict]:
    out: list = []
    record: object = prior
    for off in offsets_min:
        at = NOW + off * 60 - 5
        rows = [_row("local", "machine-a", 5.0, sampled_at=at), _row("far-1", "gipsy", 95.0, sampled_at=at)]
        fleet_live.write_live_snapshot(rows, at)
        capacity_record.stamp({"cores_logical": 8, "load_pct": 5.0, "ram_avail_mb": 9000}, now=NOW + off * 60)
        record = watch._balance_tick("repo", out.append, record, now=NOW + off * 60)
    return out, record  # type: ignore[return-value]


def _gipsy_busy() -> None:
    _seed([_row("local", "machine-a", 5.0), _row("far-1", "gipsy", 95.0)])
    _stamp_local(5.0)


def test_repeated_ticks_inside_one_threshold_emit_one_line_total() -> None:
    _gipsy_busy()
    out, _ = _run_ticks([0, 1, 2, 3, 4, 5, 6], _rec({"local": NOW - 16 * 60}))
    assert len(out) == 1 and "IDLE-BOX machine-a idle 16m" in out[0]


def test_crossing_the_next_threshold_does_not_re_announce_an_idle_episode() -> None:
    _gipsy_busy()
    out, _ = _run_ticks([0, 5, 10, 13, 14, 15, 20], _rec({"local": NOW - 16 * 60}))
    assert len(out) == 1 and "idle 16m" in out[0]


def test_a_changed_busy_set_does_not_re_announce_an_idle_episode() -> None:
    _gipsy_busy()
    out: list = []
    rec = watch._balance_tick("repo", out.append, _rec({"local": NOW - 16 * 60}), now=NOW)
    rec = watch._balance_tick("repo", out.append, rec, now=NOW + 60)
    assert len(out) == 1
    _seed([_row("local", "machine-a", 5.0), _row("far-1", "gipsy", 95.0), _row("far-2", "other", 95.0)])
    rec = watch._balance_tick("repo", out.append, rec, now=NOW + 120)
    rec = watch._balance_tick("repo", out.append, rec, now=NOW + 180)
    assert len(out) == 1


def test_one_idle_episode_wakes_once_across_a_changed_busy_list_and_minute_count() -> None:
    _seed([_row("local", "machine-a", 5.0), _row("far-1", "gipsy", 95.0), _row("far-2", "other", 95.0)])
    _stamp_local(5.0)
    out: list = []
    rec = watch._balance_tick("repo", out.append, _rec({"local": NOW - 15 * 60}), now=NOW)
    assert len(out) == 1 and "idle 15m while work on gipsy,other" in out[0]
    rec = json.loads(json.dumps(rec))
    at = NOW + 60 - 5
    fleet_live.write_live_snapshot(
        [_row("local", "machine-a", 5.0, sampled_at=at), _row("far-2", "other", 95.0, sampled_at=at)], at
    )
    capacity_record.stamp({"cores_logical": 8, "load_pct": 5.0, "ram_avail_mb": 9000}, now=NOW + 60)
    rec = watch._balance_tick("repo", out.append, rec, now=NOW + 60)
    assert len(out) == 1
    assert rec["emitted"] == {"local": {}}
    rec = watch._balance_record(json.loads(json.dumps(rec)))
    assert rec[1] == {"local": {}}


def test_a_box_that_stops_idling_announces_afresh_next_episode() -> None:
    _gipsy_busy()
    out: list = []
    rec = watch._balance_tick("repo", out.append, _rec({"local": NOW - 16 * 60}), now=NOW)
    _stamp_local(90.0)
    rec = watch._balance_tick("repo", out.append, rec, now=NOW + 60)
    assert rec["emitted"] == {} and rec["dwell"] == {}
    capacity_record.stamp({"cores_logical": 8, "load_pct": 5.0, "ram_avail_mb": 9000}, now=NOW + 120)
    rec = watch._balance_tick("repo", out.append, rec, now=NOW + 120)
    rec = watch._balance_tick("repo", out.append, _rec({"local": NOW - 16 * 60 + 120}) | {"emitted": rec["emitted"]}, now=NOW + 120)
    assert len(out) == 2


def test_an_old_shape_flat_record_reads_unmeasured_and_never_alerts() -> None:
    _gipsy_busy()
    out, rec = _run_ticks([0], {"local": NOW - 16 * 60})
    assert len(out) == 1 and out[0].startswith("UNMEASURED machine-a")
    assert rec["dwell"] == {"local": NOW} and rec["seen"] == {"local": NOW}


def test_an_empty_seen_with_a_nonempty_dwell_reads_unmeasured() -> None:
    _gipsy_busy()
    out, _ = _run_ticks([0], {"dwell": {"local": NOW - 16 * 60}, "emitted": {}, "seen": {}})
    assert len(out) == 1 and out[0].startswith("UNMEASURED machine-a")


def test_the_persisted_seen_survives_an_idle_box_alert() -> None:
    _gipsy_busy()
    out: list = []
    rec = _tick(_rec({"local": NOW - 16 * 60}), out)
    assert out and rec["seen"] == {"local": NOW}


def test_the_emitted_marker_survives_the_save_and_load_round_trip(tmp_path: Path) -> None:
    _gipsy_busy()
    (tmp_path / "repo").mkdir()
    repo = str(tmp_path / "repo")
    out: list = []
    rec = watch._balance_tick(repo, out.append, _rec({"local": NOW - 16 * 60}), now=NOW)
    assert watch.save_prev_parked(repo, {}, balance=rec)
    rec2 = watch._balance_tick(repo, out.append, watch._load_prev_record(repo).get("balance"), now=NOW + 60)
    assert len(out) == 1 and rec2 == rec | {"dwell": rec2["dwell"], "seen": rec2["seen"]}


def test_a_gap_spanning_dwell_emits_unmeasured_not_idle_box() -> None:
    _gipsy_busy()
    out: list = []
    prior = {"dwell": {"local": NOW - 1444 * 60}, "emitted": {}, "seen": {"local": NOW - 1444 * 60}}
    rec = _tick(prior, out)
    assert len(out) == 1 and out[0].startswith("UNMEASURED machine-a") and "IDLE-BOX" not in out[0].split(" -- ")[0]
    assert rec["dwell"] == {"local": NOW} and rec["seen"] == {"local": NOW}


def test_a_stale_prior_dwell_box_emits_unmeasured_once() -> None:
    fleet_live.write_live_snapshot(
        [_row("local", "machine-a", 95.0), _row("far-1", "gipsy", 5.0, sampled_at=NOW - 3600)], NOW - 5
    )
    _stamp_local(95.0)
    out: list = []
    rec = _tick({"dwell": {"far-1": NOW - 1346 * 60}, "emitted": {}, "seen": {"far-1": NOW - 60}}, out)
    assert len(out) == 1 and out[0].startswith("UNMEASURED gipsy")
    assert _tick(rec, out) == rec and len(out) == 1


def test_a_fresh_genuinely_idle_box_still_alerts_with_a_recent_seen() -> None:
    _gipsy_busy()
    out: list = []
    _tick({"dwell": {"local": NOW - 16 * 60}, "emitted": {}, "seen": {"local": NOW - 23 * 60}}, out)
    assert out == ["IDLE-BOX machine-a idle 16m while work on gipsy -- route via groupem.fleet_book"]


def test_a_booked_far_box_with_held_vram_and_idle_gpu_is_never_named_idle() -> None:
    gpus = [{"index": 0, "util_pct": 2.0, "vram_used_mib": 4449}]
    far = _row("far-1", "gipsy", 5.0, gpus=gpus)
    _seed([_row("local", "machine-a", 95.0), far])
    _stamp_local(95.0)
    grants = capacity_admit.grants_path()
    grants.parent.mkdir(parents=True, exist_ok=True)
    grants.write_text(
        json.dumps({"run": "r1", "box_id": "far-1", "granted_at": NOW - 10, "ttl_s": 600}) + "\n",
        encoding="utf-8",
    )
    out: list = []
    dwell = _tick(_rec({"far-1": NOW - 16 * 60}), out)
    assert not any("IDLE-BOX" in line for line in out)
    assert "far-1" not in dwell["dwell"]


def test_a_far_box_with_only_held_vram_is_never_named_idle() -> None:
    gpus = [{"index": 0, "util_pct": 2.0, "vram_used_mib": 4449}]
    _seed([_row("local", "machine-a", 95.0), _row("far-1", "gipsy", 5.0, gpus=gpus)])
    _stamp_local(95.0)
    out: list = []
    dwell = _tick(_rec({"far-1": NOW - 16 * 60}), out)
    assert out == [] and "far-1" not in dwell["dwell"]


def _gipsy_worker_tick(tree_age_s: object) -> tuple[list, dict]:
    worker = {"pid": 3557737, "pcpu": 128.0, "session": "?", "tree_age_s": tree_age_s}
    far_row = _row("far-1", "gipsy", 5.0, gpu_util=0.0, top_cpu=[worker])
    _seed([_row("local", "machine-a", 95.0), far_row])
    _stamp_local(95.0)
    out: list = []
    dwell = _tick(_rec({"far-1": NOW - 52 * 60}), out)
    return out, dwell


def test_a_far_box_whose_53m_job_tree_has_a_hot_worker_is_never_named_idle() -> None:
    out, dwell = _gipsy_worker_tick(3220)
    assert not any("IDLE-BOX" in line for line in out)
    assert "far-1" not in dwell["dwell"]


def test_a_far_box_whose_hot_worker_tree_is_young_is_still_named_idle() -> None:
    out, _ = _gipsy_worker_tick(120)
    assert any("IDLE-BOX gipsy idle 52m" in line for line in out)


@pytest.mark.parametrize(
    "gpus",
    [
        [{"index": 0, "util_pct": 0.0, "vram_used_mib": 10}],
        [{"index": 0, "util_pct": 0.0, "unified": True}],
    ],
)
def test_the_top_level_vram_fallback_is_ignored_when_a_gpu_entry_measured_or_is_unified(gpus: list) -> None:
    from coordinator_core.group_em import fleet_balance as fb

    row = _row("far-1", "gipsy", 5.0, gpus=gpus, vram_used_mib=4320)
    assert fb.is_idle(row, NOW)
    assert not fb.is_idle(_row("far-1", "gipsy", 5.0, vram_used_mib=4320), NOW)
