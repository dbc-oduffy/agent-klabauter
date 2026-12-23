"""Box room: what fits beside the running jobs, the printed line and the room-while-queued alert."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.group_em import box_registry, box_room, capacity_admit, job_peaks, slot_grant
from coordinator_core.group_em.fleet_balance import FRESH_S, IDLE_DWELL_S, TICK_GAP_S

pytestmark = pytest.mark.complete

NOW = 1_000_000.0
GB = 1024
CUDA = {"cuda": True, "metal": False, "ue": True, "p4": True, "arch": "AMD64"}


def _row(box: str = "machine-a", **over) -> dict:
    return {
        "box": box, "alias": box, "os": "Windows", "state": "ok", "age_s": 5.0, "ram_total_mb": 126 * GB,
        "ram_free_mb": 49 * GB, "commit_limit_mb": 200 * GB, "commit_used_mb": 100 * GB, "sessions": 3, "jobs": [],
        "gpus": [{"index": 0, "name": "RTX 5090", "vram_total_mib": 32 * GB, "vram_used_mib": 8 * GB}],
        "growth": {"ram_mb": 6 * GB, "vram_mib": {"0": 2 * GB}}, "ability": CUDA, **over,
    }


def _job(ram_gb: float = 8, vram_gb: float = 0, **over) -> dict:
    return {"run": "q1", "job_type": "t", "ram_mb": ram_gb * GB, "vram_mib": vram_gb * GB or None, "need_known": True, **over}


def _after_dwell(rows: list, queued: list, **kw) -> list:
    _, dwell, seen = box_room.scan_room(rows, queued, {}, {}, NOW, **kw)
    return box_room.scan_room(rows, queued, dwell, seen, NOW + IDLE_DWELL_S, **kw)[0]


def test_a_part_filled_box_alerts_after_the_dwell_and_not_before() -> None:
    alerts, dwell, seen = box_room.scan_room([_row()], [_job(8, 10)], {}, {}, NOW)
    assert alerts == [] and dwell == seen == {"machine-a": NOW}
    (alert,) = _after_dwell([_row()], [_job(8, 10)])
    assert (alert["box"], alert["run"], alert["ram_mb"], alert["vram_mib"]) == ("machine-a", "q1", 43 * GB, 22 * GB)


@pytest.mark.parametrize("job", [_job(44), _job(8, 23)])
def test_a_job_too_big_for_the_room_never_alerts(job: dict) -> None:
    assert _after_dwell([_row()], [job]) == []


def test_nothing_queued_or_a_stale_or_unreachable_row_never_alerts() -> None:
    assert _after_dwell([_row()], []) == []
    assert _after_dwell([_row(age_s=FRESH_S + 1)], [_job()]) == []
    assert _after_dwell([_row(state="unreachable")], [_job()]) == []


def test_a_watch_gap_restarts_the_clock() -> None:
    late = NOW + TICK_GAP_S + 1
    alerts, dwell, _ = box_room.scan_room([_row()], [_job()], {"machine-a": NOW}, {"machine-a": NOW}, late)
    assert alerts == [] and dwell == {"machine-a": late}


def test_a_card_or_unreal_job_needs_a_box_that_has_it() -> None:
    mac = _row("mini", ability={"cuda": False, "metal": True, "ue": False})
    assert _after_dwell([mac], [_job(8, 4)]) == [] and _after_dwell([_row(ability=None)], [_job(8, 4)]) == []
    assert _after_dwell([mac], [_job(8, job_type="unreal-editor")]) == []
    assert len(_after_dwell([mac], [_job(8)])) == 1


def test_a_job_of_unknown_need_alerts_and_says_so() -> None:
    (alert,) = _after_dwell([_row()], [box_room._job("q", "never-ran", None, None)])
    assert alert["need_known"] is False


def test_commit_bounds_ram_room_and_an_unmeasured_axis_stays_unmeasured() -> None:
    assert box_room.room(_row(commit_used_mb=190 * GB))["ram_mb"] == 4 * GB
    row = _row(ram_free_mb=None, gpus=[{"index": 0, "name": "RTX 5090", "vram_total_mib": 32 * GB}])
    free = box_room.room(row)
    assert free["ram_mb"] is None and free["vram_mib"] is None
    (line,) = box_room.box_lines([row], now=NOW)
    assert "RAM unmeasured/126 GB free" in line and "RTX 5090 unmeasured/32 GB free" in line
    assert "room unmeasured RAM, unmeasured card" in line and " 0 GB" not in line


def test_unknown_growth_means_no_known_room() -> None:
    row = _row(growth=None)
    assert box_room.room(row)["ram_mb"] is None and _after_dwell([row], [_job()]) == []
    (line,) = box_room.box_lines([row], peaks={"tier-t": {"ram_mb": GB, "samples": 9}}, now=NOW)
    assert "growth of booked jobs unmeasured | room unmeasured RAM, unmeasured card" in line and "also fits" not in line


def test_a_grant_the_box_reports_itself_is_charged_once() -> None:
    held = [{"run": "g1", "ram_mb": 10 * GB, "vram_mib": 5 * GB, "gpu_index": 0}]
    assert box_room.room(_row(jobs=[{"run": "g1"}]), held)["ram_mb"] == 43 * GB
    free = box_room.room(_row(), held)
    assert (free["ram_mb"], free["vram_mib"]) == (33 * GB, 17 * GB)


def test_room_is_per_card_and_a_booking_without_a_card_lowers_each() -> None:
    cards = [{"index": i, "vram_total_mib": 32 * GB, "vram_used_mib": u * GB} for i, u in ((0, 8), (1, 20))]
    free = box_room.room(_row(gpus=cards, growth={"ram_mb": 0, "vram_mib": {"0": 20 * GB, "": 1 * GB}}))
    assert (free["vram_mib"], free["gpu_index"]) == (11 * GB, 1)


def test_unified_memory_room_is_the_ram_room() -> None:
    free = box_room.room(_row(gpus=[{"index": 0, "name": "M4", "unified": True}], growth={"ram_mb": 0}))
    assert free["shared"] and free["vram_mib"] == free["ram_mb"] == 49 * GB


def test_fits_skips_one_off_names_rare_types_and_jobs_the_box_cannot_run() -> None:
    peaks = {
        "unreal-editor": {"ram_mb": 20 * GB, "samples": 5}, "tier-t": {"ram_mb": 4 * GB, "samples": 90},
        "train": {"ram_mb": 8 * GB, "vram_mib": 20 * GB, "samples": 4}, "rare": {"ram_mb": 9 * GB, "samples": 2},
        "ask-workflow-0a1b2c3d": {"ram_mb": 9 * GB, "samples": 9}, "job-6d636d19986e": {"ram_mb": 9 * GB, "samples": 9},
        "huge": {"ram_mb": 90 * GB, "samples": 9}, "bad": "x",
    }
    free = box_room.room(_row())
    assert box_room.fits(free, peaks, CUDA) == [("unreal-editor", 2), ("train", 1), ("tier-t", 10)]
    assert box_room.fits(free, peaks, {"cuda": False}) == [("tier-t", 10)]
    one_off = {f"slug-workflow-{i:08x}": {"ram_mb": GB, "samples": 9} for i in range(50)}
    assert "also fits" not in box_room.box_lines([_row()], peaks=one_off, now=NOW)[0]


def test_one_line_per_physical_box_from_its_newest_row() -> None:
    old = _row("box-1", alias="mini", age_s=200.0, ram_free_mb=1 * GB)
    new = _row("mac-mini", alias="mini", os="Darwin")
    (line,) = box_room.box_lines([old, new, _row("mini", alias="mini", age_s=90.0)], now=NOW)
    assert line.startswith("box mini Darwin | RAM 49/126 GB free | RTX 5090 24/32 GB free | runs CUDA, UE, p4 | ")
    assert "booked jobs may still take up to 6 GB RAM, 2 GB card | room 43 GB RAM, 22 GB card" in line


def test_a_box_without_a_fresh_answer_prints_no_free_figure() -> None:
    stale, gone = box_room.box_lines([_row(age_s=1200.0), _row("sparks", state="unreachable")], now=NOW)
    assert "stale, sampled 20m ago" in stale and "unreachable" in gone
    assert all("free" not in x and "room" not in x and "126 GB" in x for x in (stale, gone))
    assert "no measurable card" in box_room.box_lines([_row(gpus=[])], now=NOW)[0]


def test_garbage_never_raises() -> None:
    assert box_room.box_lines(None) == [] and box_room.scan_room(5, [{}], None, None, NOW) == ([], {}, {})
    assert box_room.scan_room([_row(gpus=7)], [_job()], {"a": 1.0}, {}, NOW)[0] == []


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    box_registry.ensure_identity(tmp_path)
    return tmp_path


def _sample(box: str) -> dict:
    return {"box_id": box, "stale": False, "age_s": 1.0, "ram_avail_mb": 40 * GB, "gpus": [], "jobs": []}


def test_growth_sums_what_the_boxs_grants_may_still_take(home: Path) -> None:
    now, local = time.time(), box_registry.local_box_id(home)
    capacity_admit.admit("a", "t", _sample(local), {"ram_mb": 10 * GB}, home=home, now=now)
    capacity_admit.admit("b", "t", _sample(local), {"ram_mb": 5 * GB}, home=home, now=now)
    held = capacity_admit.read_held(None, home, now)
    assert box_room.growth_of(held, _sample(local), now) == {"ram_mb": 15 * GB, "vram_mib": {}}
    running = {**_sample(local), "jobs": [{"run": "a", "peak_ram_mb": 8 * GB}]}
    assert box_room.growth_of(held, running, now)["ram_mb"] == 7 * GB


def test_foreign_held_leaves_out_this_boxs_own_grants(home: Path) -> None:
    for run, box in (("own", box_registry.local_box_id(home)), ("far", "machine-a")):
        assert capacity_admit.admit(run, "t", _sample(box), {"ram_mb": GB}, home=home)["grant"]
    assert {k: [r["run"] for r in v] for k, v in box_room.foreign_held(home).items()} == {"machine-a": ["far"]}


def test_queued_work_reads_refusals_and_live_vacant_seat_waiters(home: Path) -> None:
    now = time.time()
    sample = _sample("machine-a")
    job_peaks.record("measured", {"ram_mb": 90 * GB}, home)
    capacity_admit.admit("w1", "measured", sample, job_peaks.peak("measured", home), home=home, now=now)
    capacity_admit.admit("w2", "new", sample, None, home=home, declared={"ram_mb": 80 * GB}, now=now)
    capacity_admit.admit("w3", "new", sample, None, home=home, now=now)
    folder = slot_grant._capacity_path("s", "r", None).parent
    folder.mkdir(parents=True, exist_ok=True)
    for name, age in (("live", 10), ("lapsed", slot_grant.CAPACITY_WAIT_TTL_S + 10)):
        (folder / f"s.{name}.json").write_text(json.dumps({
            "schema_version": slot_grant.SCHEMA_VERSION, "kind": slot_grant.CAPACITY_WAIT_KIND, "run": name,
            "declared_peak_mb": 4096.0, "last_seen": slot_grant._iso(now - age),
        }), encoding="utf-8")
    got = {j["run"]: (j["ram_mb"], j["need_known"]) for j in box_room.queued_work(home, now)}
    assert got == {"w1": (90 * GB, True), "w2": (80 * GB, True), "w3": (None, False), "live": (4096.0, True)}


def test_a_peak_without_a_card_figure_keeps_the_card_need_of_the_refusal(home: Path, monkeypatch) -> None:
    monkeypatch.setattr(box_room.capacity_admit, "read_waits", lambda *a: [
        {"run": "j", "job_type": "train", "ram_mb": 100.0, "vram_mib": 20000.0}])
    monkeypatch.setattr(box_room.job_peaks, "_load", lambda path: {"train": {"ram_mb": 900.0, "samples": 5}})
    (job,) = box_room.queued_work(home, 0.0)
    assert (job["ram_mb"], job["vram_mib"]) == (900.0, 20000.0)
    assert not box_room.can_run(job, {"cuda": False})
