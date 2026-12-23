"""The watch prints each box's room and wakes the Group EM when a box has room while work is queued."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

import pytest

from coordinator_core.group_em import box_registry, box_room, capacity_admit, fleet_live, watch

pytestmark = pytest.mark.complete

GB = 1024
START = 1_800_000_000.0


class _Clock:
    def __init__(self) -> None:
        self.now = START

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Clock:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    box_registry.ensure_identity(home)
    made = _Clock()
    monkeypatch.setattr(watch, "_await_fleet_refresh", lambda: _seed(made.now))
    monkeypatch.setattr(watch, "_box_room_lines", lambda: box_room.box_lines(watch._balance_rows(made.now)[0], now=made.now))
    monkeypatch.setattr(watch, "kick_remote_refresh", lambda: None)
    monkeypatch.setattr(watch, "kick_admission_drain", lambda: None)
    monkeypatch.setattr(watch, "_saturation_between_ticks", lambda *a, **k: [])

    def _tick(repo_root, stream=None, **_kw) -> int:
        emit = lambda line: print(line, file=stream)  # noqa: E731
        made.record = watch._balance_tick(repo_root, emit, getattr(made, "record", None), now=made.now)
        return 0

    monkeypatch.setattr(watch, "tick_once", _tick)
    return made


def _seed(now: float) -> None:
    fleet_live.write_live_snapshot([{
        "box": "machine-a", "alias": "machine-a", "os": "Windows", "state": "ok", "sampled_at": now, "cores": 24, "cpu_pct": 95.0,
        "sessions": 9, "ram_total_mb": 126 * GB, "ram_free_mb": 49 * GB, "jobs": [{"run": "busy"}],
        "growth": {"ram_mb": 6 * GB, "vram_mib": {}}, "ability": {"cuda": True},
        "gpus": [{"index": 0, "name": "RTX 5090", "vram_total_mib": 32 * GB, "vram_used_mib": 8 * GB}],
    }], now)


def _queue(ram_gb: float) -> None:
    sample = {"box_id": "mini", "stale": False, "ram_avail_mb": 1.0, "gpus": [], "jobs": []}
    # The watch reads the wait at a time the test moves; stamp it as still asking then.
    reply = capacity_admit.admit("job-7", "t", sample, None, declared={"ram_mb": ram_gb * GB}, now=START + 1200)
    assert reply["grant"] is False


def _run(clock: _Clock, iterations: int = 4) -> list[str]:
    out = io.StringIO()
    assert watch.until_event("repo", stream=out, sleep_fn=clock.sleep, max_iterations=iterations) == 0
    return out.getvalue().splitlines()


def test_until_event_wakes_with_the_room_line_and_then_the_box_lines(clock: _Clock) -> None:
    _queue(20)
    event, box = _run(clock)
    assert event.endswith(
        "BOX-ROOM machine-a room 43 GB RAM, 24 GB card for 23m while job-7 is queued -- place it now or name the checked conflict"
    )
    assert "box machine-a Windows | RAM 49/126 GB free | RTX 5090 24/32 GB free" in box


@pytest.mark.parametrize("ram_gb", [None, 60])
def test_nothing_queued_or_nothing_that_fits_is_no_event(clock: _Clock, ram_gb) -> None:
    if ram_gb:
        _queue(ram_gb)
    assert _run(clock) == []


def test_one_line_per_episode_and_the_clock_survives_the_record(clock: _Clock) -> None:
    _queue(20)
    lines: list = []
    record = None
    for at in (0, 960, 1500):
        _seed(START + at)
        record = json.loads(json.dumps(watch._balance_tick("repo", lines.append, record, now=START + at)))
    assert [x.split()[0] for x in lines] == ["BOX-ROOM"]
    assert record["room"]["dwell"] == {"machine-a": START} and record["room"]["emitted"] == ["machine-a"]


def test_a_room_failure_keeps_its_clock_and_the_idle_check(clock: _Clock, monkeypatch) -> None:
    monkeypatch.setattr(box_room, "queued_work", lambda *a: 1 / 0)
    room = {"dwell": {"machine-a": 5.0}, "seen": {"machine-a": 5.0}, "emitted": []}
    record = watch._balance_tick("repo", lambda line: None, {"dwell": {}, "emitted": {}, "room": room}, now=START)
    assert record["room"] == room


def test_this_boxs_row_carries_the_growth_of_its_own_ledger(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    from coordinator_core.group_em import capacity_record

    local, now = box_registry.ensure_identity(tmp_path), time.time()
    assert capacity_record.stamp({"ram_avail_mb": 50 * GB, "gpus": [], "jobs": []}, tmp_path, now=now)
    sample = capacity_record.read({"box_id": local, "root": tmp_path}, now)
    assert capacity_admit.admit("mine", "t", sample, None, declared={"ram_mb": 5 * GB}, now=now)["grant"]
    (row,) = [r for r in watch._balance_rows(now)[0] if r["box"] == local]
    assert row["growth"]["ram_mb"] == 5 * GB and row["ability"]["arch"]
    (line,) = watch._box_room_lines()
    assert "booked jobs may still take up to 5 GB RAM" in line


def test_an_unmeasured_tick_neither_ends_the_episode_nor_wakes_again(clock: _Clock) -> None:
    _queue(20)
    lines: list = []
    record = None
    for at, fresh in ((0, True), (960, True), (1360, False), (1400, True), (2500, True)):
        if fresh:
            _seed(START + at)
        record = watch._balance_tick("repo", lines.append, record, now=START + at)
    assert [x.split()[0] for x in lines] == ["BOX-ROOM"]
    assert record["room"]["dwell"] == {"machine-a": START}


def test_the_refresh_wait_outlasts_a_box_silent_on_both_routes(monkeypatch) -> None:
    waited: list = []

    class _Refresh:
        def join(self, timeout: float) -> None:
            waited.append(timeout)

    monkeypatch.setattr(watch, "kick_fleet_refresh", lambda: _Refresh())
    watch._await_fleet_refresh()
    assert waited[0] > 2 * fleet_live.DEFAULT_TIMEOUT_S * fleet_live._TIMEOUT_GRACE
