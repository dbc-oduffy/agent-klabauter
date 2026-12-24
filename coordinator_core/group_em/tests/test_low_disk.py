"""low_disk: floors, fast fall, shared stamps, bounded probe and fan-out. Nothing here sends to a real session."""

from __future__ import annotations

import getpass
import json
import os
import subprocess
import threading
from collections import namedtuple
from types import SimpleNamespace

import pytest

from coordinator_core import temp_layout
from coordinator_core.agent_pipe import session_socket
from coordinator_core.group_em import low_disk
from coordinator_core.session import harness_registry

pytestmark = pytest.mark.complete

_Usage = namedtuple("_Usage", "total used free")
_GB = 1024**3
NOW = 1_800_000_000.0


@pytest.fixture
def disk(tmp_path, monkeypatch):
    temp_root = tmp_path / "tmproot"
    pytest_root = temp_root / f"pytest-of-{getpass.getuser()}"
    scratch = tmp_path / "scratch"
    for i in range(3):
        (pytest_root / f"pytest-{i}" / "deep").mkdir(parents=True)
    (scratch / "one" / "deep").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setattr(low_disk.tempfile, "gettempdir", lambda: str(temp_root))
    monkeypatch.setattr(temp_layout, "scratch_root", lambda: scratch)
    for name in ("_stamp_cache", "_held_stamps", "_stuck"):
        monkeypatch.setattr(low_disk, name, {})
    monkeypatch.setattr(low_disk, "_samples", low_disk.deque())
    state = SimpleNamespace(free=50 * _GB, probes=0, temp_root=temp_root, pytest_root=pytest_root,
                            scratch=scratch, home=tmp_path / "home")

    def _usage(path):
        state.probes += 1
        return _Usage(500 * _GB, 0, state.free)

    monkeypatch.setattr(low_disk.shutil, "disk_usage", _usage)
    return state


def _stamp(disk, name="low-disk.stamp"):
    return disk.home / "group-em" / name


@pytest.mark.parametrize(
    "free, level",
    [(100 * _GB, None), (100 * _GB - 1, "LOW"), (30 * _GB, "LOW"), (30 * _GB - 1, "CRITICAL")],
)
def test_each_floor_from_both_sides(disk, free, level):
    disk.free = free
    alert = low_disk.check(NOW)
    assert (alert.level if alert else None) == level
    assert disk.probes == 1


def test_line_names_holders_and_floor_reason(disk):
    disk.free = 10 * _GB
    line = low_disk.check(NOW).line
    assert line == (
        f"LOW-DISK CRITICAL free=10GB drive={disk.temp_root} pytest-entries=3 "
        f"scratch-entries=1 scratch={disk.scratch} reason=floor"
    )


def test_unlistable_holder_is_left_out_and_alert_goes(disk, monkeypatch):
    def _fail():
        raise OSError("no scratch")

    monkeypatch.setattr(temp_layout, "scratch_root", _fail)
    line = low_disk.check(NOW).line
    assert "pytest-entries=3" in line and "scratch" not in line


def test_scandir_never_goes_below_a_holder_and_nothing_spawns(disk, monkeypatch):
    scanned = []
    real = os.scandir
    monkeypatch.setattr(low_disk.os, "scandir", lambda p: scanned.append(str(p)) or real(p))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    assert low_disk.check(NOW) is not None
    under = [p for p in scanned if p.startswith((str(disk.pytest_root), str(disk.scratch)))]
    assert under == [str(disk.pytest_root), str(disk.scratch)]


@pytest.mark.parametrize("drop_gb, level", [(150, "CRITICAL"), (15, None)])
def test_fast_fall_above_the_first_floor(disk, drop_gb, level):
    disk.free = 300 * _GB
    assert low_disk.check(NOW) is None
    disk.free = (300 - drop_gb) * _GB
    alert = low_disk.check(NOW + 300)
    assert (alert.level if alert else None) == level
    if alert:
        assert alert.line.endswith(f"reason=falling {drop_gb}GB in 5min")


def test_big_but_slow_fall_is_silent(disk):
    disk.free = 500 * _GB
    low_disk.check(NOW)
    disk.free = 475 * _GB
    assert low_disk.check(NOW + 300) is None


def test_escalation_passes_a_recent_low_and_low_never_follows_critical(disk):
    assert low_disk.check(NOW).level == "LOW"
    assert low_disk.check(NOW + 10) is None
    disk.free = 10 * _GB
    assert low_disk.check(NOW + 20).level == "CRITICAL"
    disk.free = 50 * _GB
    assert low_disk.check(NOW + 30) is None
    assert low_disk.check(NOW + 4000).level == "LOW"


def test_stamp_written_or_removed_by_another_process_is_seen_at_once(disk):
    assert low_disk.check(NOW) is not None
    _stamp(disk).unlink()
    assert low_disk.check(NOW + 10) is not None
    assert low_disk.check(NOW + 20) is None
    _stamp(disk).write_text(repr(NOW - 7200), encoding="utf-8")
    assert low_disk.check(NOW + 30) is not None


def test_rate_limited_check_opens_no_file(disk, monkeypatch):
    low_disk.check(NOW)
    low_disk.check(NOW + 10)
    monkeypatch.setattr("builtins.open", lambda *a, **k: pytest.fail("opened"))
    assert low_disk.check(NOW + 20) is None


def test_two_concurrent_claimants_give_one_alert(disk, monkeypatch):
    barrier = threading.Barrier(2)
    real = low_disk._claim
    monkeypatch.setattr(low_disk, "_claim", lambda level, now: barrier.wait(5) is not None and real(level, now))
    results = []
    threads = [threading.Thread(target=lambda: results.append(low_disk.check(NOW))) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(results) == 2 and len([r for r in results if r]) == 1


def test_unwritable_stamp_still_alerts_and_holds_the_window(disk, monkeypatch):
    def _full(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(low_disk, "atomic_write_bytes", _full)
    assert low_disk.check(NOW) is not None
    assert low_disk.check(NOW + 10) is None


def test_hung_probe_returns_none_and_starts_no_second(disk, monkeypatch):
    release = threading.Event()
    calls = []

    def _hang(path):
        calls.append(path)
        release.wait(10)
        return _Usage(0, 0, 0)

    monkeypatch.setattr(low_disk.shutil, "disk_usage", _hang)
    monkeypatch.setattr(low_disk, "_PROBE_SECONDS", 0.05)
    try:
        assert low_disk.check(NOW) is None
        assert low_disk.check(NOW + 15) is None
        assert len(calls) == 1
    finally:
        release.set()


def test_registry_floor_override_and_clamp(disk, tmp_path):
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "registry.local.toml").write_text(
        f'"group_em.low_disk_free_bytes" = "{40 * _GB}"\n"group_em.low_disk_critical_bytes" = "{60 * _GB}"\n',
        encoding="utf-8",
    )
    disk.free = 30 * _GB
    assert low_disk.check(NOW).level == "LOW"
    disk.free = 19 * _GB
    assert low_disk.check(NOW + 10).level == "CRITICAL"


def test_registry_fall_override_raises_the_drop_needed(disk, tmp_path):
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "registry.local.toml").write_text(
        f'"group_em.low_disk_fall_bytes" = "{200 * _GB}"\n', encoding="utf-8"
    )
    disk.free = 300 * _GB
    assert low_disk.check(NOW) is None
    disk.free = 150 * _GB
    assert low_disk.check(NOW + 300) is None


def _record(cls, **extra):
    return cls(pid=1, start_epoch=1.0, cwd=None, name=None, messaging_socket_path="s", **extra)


@pytest.fixture
def fleet(monkeypatch):
    plain = harness_registry.RegistryRecord
    records = {
        "live-a": _record(plain),
        "live-b": _record(plain),
        "caller": _record(plain),
        "dead": harness_registry.RegistryRecord(pid=2, start_epoch=1.0, cwd=None),
        "codex": _record(harness_registry.HostSessionRegistryRecord),
    }
    face = next(
        obj for obj in vars(harness_registry).values()
        if isinstance(obj, type) and issubclass(obj, plain) and "far" in getattr(obj, "__dataclass_fields__", {})
    )
    records["far"] = _record(face, far=True)
    records["vendor"] = _record(face, vendor="grok")
    monkeypatch.setattr(harness_registry, "snapshot", lambda: records)
    monkeypatch.setattr(low_disk.core, "stable_pid_alive", lambda pid, a, b: pid == 1)
    sent = []
    monkeypatch.setattr(session_socket, "push", lambda sid, record, text, sender: sent.append(sid) or "socket")
    return SimpleNamespace(records=records, sent=sent)


def test_fan_out_sends_once_to_each_live_local_claude_session(disk, fleet):
    thread = low_disk.fan_out(low_disk.check(NOW), source="group-em-watch", exclude=frozenset({"caller"}))
    assert thread.daemon is False
    thread.join(10)
    assert sorted(fleet.sent) == ["live-a", "live-b"]
    last = json.loads(_stamp(disk, "low-disk-last.json").read_text(encoding="utf-8"))
    assert last["source"] == "group-em-watch" and last["level"] == "LOW"
    assert last["outcomes"] == {"live-a": "socket", "live-b": "socket"}


def test_idle_tick_claims_nothing_without_a_recipient(disk, fleet):
    everyone = dict(fleet.records)
    fleet.records.clear()
    assert low_disk.on_idle_tick(NOW) is False
    assert not _stamp(disk).exists()
    fleet.records.update(everyone)
    assert low_disk.on_idle_tick(NOW + 15) is True
    for thread in threading.enumerate():
        if thread.name == "low-disk-fan-out":
            thread.join(10)
    assert sorted(fleet.sent) == ["caller", "live-a", "live-b"]
