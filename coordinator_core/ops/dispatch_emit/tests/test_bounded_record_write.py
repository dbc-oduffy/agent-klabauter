import threading
import time

import pytest

from coordinator_core import _settings_home
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import live_run_index as idx
from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_settings_home, "machine_local_dir", lambda: tmp_path / "ml-home")


def _blocker(monkeypatch, real=None):
    gate = threading.Event()
    calls = []

    def fake(path, data, **kw) -> None:
        calls.append(path)
        gate.wait(10)
        if real is not None:
            real(path, data)

    monkeypatch.setattr(hrr, "atomic_write_bytes", fake)
    return gate, calls


def test_success_returns_none_and_writes(tmp_path: Path) -> None:
    p = tmp_path / "a.bin"
    assert hrr.bounded_write(p, b"x", 1000) is None
    assert p.read_bytes() == b"x"
    assert not hrr.write_outstanding(p)


def test_preserve_mode_defaults_true_and_passes_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []
    monkeypatch.setattr(hrr, "atomic_write_bytes", lambda path, data, **kw: seen.append(kw))
    assert hrr.bounded_write(tmp_path / "a.bin", b"x", 1000) is None
    assert hrr.bounded_write(tmp_path / "b.bin", b"x", 1000, preserve_mode=False) is None
    assert seen == [{"preserve_mode": True}, {"preserve_mode": False}]


def test_writes_past_the_outstanding_cap_stall_without_spawning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate, calls = _blocker(monkeypatch)
    try:
        for i in range(hrr.MAX_OUTSTANDING_WRITES):
            assert hrr.bounded_write(tmp_path / f"{i}.bin", b"x", 1) is hrr.STALLED
        spawned = threading.active_count()
        assert hrr.bounded_write(tmp_path / "over.bin", b"x", 1000) is hrr.STALLED
        assert threading.active_count() == spawned
        assert not hrr.write_outstanding(tmp_path / "over.bin")
    finally:
        gate.set()


def test_inline_write_counts_against_no_cap_but_still_refuses_its_own_outstanding_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, _ = _blocker(monkeypatch)
    try:
        for i in range(hrr.MAX_OUTSTANDING_WRITES):
            assert hrr.bounded_write(tmp_path / f"{i}.bin", b"x", 1) is hrr.STALLED
        assert not hrr.write_admitted(tmp_path / "over.bin")
        assert hrr.write_admitted(tmp_path / "over.bin", inline=True)
        assert not hrr.write_admitted(tmp_path / "0.bin", inline=True)
        gate.set()
        assert hrr.bounded_write(tmp_path / "inline.bin", b"y", 1000, inline=True) is None
    finally:
        gate.set()


def test_daemon_write_slots_are_released_so_the_cap_recovers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate, _ = _blocker(monkeypatch)
    paths = [tmp_path / f"{i}.bin" for i in range(hrr.MAX_OUTSTANDING_WRITES)]
    for p in paths:
        assert hrr.bounded_write(p, b"x", 1) is hrr.STALLED
    assert hrr._daemon_writes_inflight == hrr.MAX_OUTSTANDING_WRITES
    gate.set()
    for p in paths:
        assert hrr.await_inflight_write(p, 3000)
    deadline = time.monotonic() + 3
    while hrr._daemon_writes_inflight and time.monotonic() < deadline:
        time.sleep(0.01)
    assert hrr._daemon_writes_inflight == 0
    assert hrr.write_admitted(tmp_path / "next.bin")


@pytest.mark.deliberate_wall_clock(reason="bounds a blocked write that must report stalled at its deadline")
def test_blocked_write_returns_stalled_within_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate, _ = _blocker(monkeypatch)
    p = tmp_path / "a.bin"
    t0 = time.monotonic()
    try:
        assert hrr.bounded_write(p, b"x", 100) is hrr.STALLED
        assert time.monotonic() - t0 < 0.2
        assert hrr.write_outstanding(p)
    finally:
        gate.set()


@pytest.mark.deliberate_wall_clock(reason="bounds a write to a path with a blocked write outstanding that must not wait")
def test_second_write_to_outstanding_path_stalls_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate, calls = _blocker(monkeypatch)
    p = tmp_path / "a.bin"
    try:
        assert hrr.bounded_write(p, b"1", 50) is hrr.STALLED
        t0 = time.monotonic()
        assert hrr.bounded_write(p, b"2", 5000) is hrr.STALLED
        assert time.monotonic() - t0 < 0.1
        assert len(calls) == 1
    finally:
        gate.set()


def test_write_admitted_is_false_only_for_a_write_bounded_write_would_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, _ = _blocker(monkeypatch)
    p = tmp_path / "a.bin"
    try:
        assert hrr.write_admitted(p)
        assert hrr.bounded_write(p, b"1", 20) is hrr.STALLED
        assert not hrr.write_admitted(p)
        assert hrr.write_admitted(tmp_path / "other.bin")
    finally:
        gate.set()


def test_late_write_lands_and_path_frees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    gate, _ = _blocker(monkeypatch, real=atomic_write_bytes)
    p = tmp_path / "a.bin"
    assert hrr.bounded_write(p, b"late", 50) is hrr.STALLED
    gate.set()
    deadline = time.monotonic() + 3
    while hrr.write_outstanding(p) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert p.read_bytes() == b"late"
    monkeypatch.undo()
    assert hrr.bounded_write(p, b"next", 1000) is None


def test_oserror_on_worker_is_reraised_not_stalled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(path, data, **kw):
        raise PermissionError("denied")

    monkeypatch.setattr(hrr, "atomic_write_bytes", boom)
    p = tmp_path / "a.bin"
    with pytest.raises(OSError):
        hrr.bounded_write(p, b"x", 1000)
    assert not hrr.write_outstanding(p)


@pytest.mark.deliberate_wall_clock(reason="bounds a blocked index write that must return false at its deadline")
def test_live_run_index_add_returns_false_when_write_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()
    gate, _ = _blocker(monkeypatch)
    monkeypatch.setattr(idx, "WRITE_DEADLINE_MS", 100.0)
    t0 = time.monotonic()
    try:
        assert idx.add(tmp_path, "r1", 1.0) is False
        assert time.monotonic() - t0 < 0.3
    finally:
        gate.set()


def test_mutate_skips_load_while_write_outstanding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()
    gate, _ = _blocker(monkeypatch)
    monkeypatch.setattr(idx, "WRITE_DEADLINE_MS", 50.0)
    loads = []
    monkeypatch.setattr(idx, "_read_runs", lambda *a: loads.append(1) or {})
    try:
        assert idx.add(tmp_path, "r1", 1.0) is False
        assert len(loads) == 1
        assert idx.add(tmp_path, "r2", 1.0) is False
        assert len(loads) == 1
    finally:
        gate.set()


def test_inline_write_runs_on_the_caller_thread_and_clears_its_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    idents: list = []
    monkeypatch.setattr(hrr, "atomic_write_bytes", lambda path, data, **kw: idents.append(threading.get_ident()))
    monkeypatch.setattr(hrr, "_run_on_worker", lambda job: pytest.fail("inline must not hop to a worker"))
    assert hrr.bounded_write(tmp_path / "a.bin", b"x", 1000, inline=True) is None
    assert idents == [threading.get_ident()]
    assert not hrr.write_outstanding(tmp_path / "a.bin")


def test_inline_write_is_still_refused_while_one_is_outstanding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate, _calls = _blocker(monkeypatch)
    try:
        assert hrr.bounded_write(tmp_path / "a.bin", b"x", 20) is hrr.STALLED
        assert hrr.bounded_write(tmp_path / "a.bin", b"y", 1000, inline=True) is hrr.STALLED
    finally:
        gate.set()
