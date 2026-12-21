"""Behavior of the idle-tick watch gate: unchanged skips, every change kind runs."""

from __future__ import annotations

import os
import time

import pytest

from coordinator_core.warm import idle_watch
from coordinator_core.warm.idle_watch import GATE


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    GATE.reset_for_test()
    monkeypatch.setattr(idle_watch, "_pid_alive", lambda pid: pid in _ALIVE)
    monkeypatch.setattr(idle_watch, "_pid_birth", lambda pid: _ALIVE.get(pid))
    _ALIVE.clear()
    yield
    GATE.reset_for_test()


_ALIVE: dict = {}


def _old(path, secs=60):
    t = time.time() - secs
    os.utime(path, (t, t))


class Leg:
    def __init__(self, reads=(), due=None, pids=(), busy=False, unknown=False, raises=False):
        self.reads, self.due, self.pids = list(reads), due, list(pids)
        self.busy, self.unknown, self.raises = busy, unknown, raises
        self.calls = 0

    def __call__(self):
        self.calls += 1
        for p in self.reads:
            idle_watch.note_path(p)
        if self.due is not None:
            idle_watch.note_due(self.due)
        for pid, birth in self.pids:
            idle_watch.note_pid(pid, birth)
        if self.busy:
            idle_watch.note_busy()
        if self.unknown:
            idle_watch.note_unknown()
        if self.raises:
            raise RuntimeError("boom")
        return True


def _file(tmp_path, name="a"):
    p = tmp_path / name
    p.write_text("x")
    _old(p)
    return str(p)


def test_unchanged_skips_and_changed_created_deleted_run(tmp_path):
    p = _file(tmp_path)
    leg = Leg(reads=[p])
    GATE.run("k", leg, 100.0)
    assert GATE.run("k", leg, 101.0) is False
    assert leg.calls == 1
    (tmp_path / "a").write_text("changed!")
    _old(tmp_path / "a", 30)
    GATE.run("k", leg, 102.0)
    assert leg.calls == 2
    assert GATE.run("k", leg, 103.0) is False
    os.unlink(p)
    GATE.run("k", leg, 104.0)
    assert leg.calls == 3


def test_missing_path_is_a_valid_signature_and_creation_runs(tmp_path):
    p = str(tmp_path / "later")
    leg = Leg(reads=[p])
    GATE.run("k", leg, 1.0)
    GATE.run("k", leg, 2.0)
    assert leg.calls == 1
    (tmp_path / "later").write_text("x")
    GATE.run("k", leg, 3.0)
    assert leg.calls == 2


def test_skip_returns_recorded_busy_answer_never_acted(tmp_path):
    p = _file(tmp_path)
    busy = Leg(reads=[p], busy=True)
    assert GATE.run("b", busy, 1.0) is True
    assert GATE.run("b", busy, 2.0) is True
    assert busy.calls == 1
    acted = Leg(reads=[p])
    assert GATE.run("a", acted, 1.0) is True
    assert GATE.run("a", acted, 2.0) is False


def test_passed_deadline_runs(tmp_path):
    leg = Leg(reads=[_file(tmp_path)], due=50.0)
    GATE.run("k", leg, 10.0)
    GATE.run("k", leg, 49.0)
    assert leg.calls == 1
    GATE.run("k", leg, 50.0)
    assert leg.calls == 2


def test_earliest_due_wins(tmp_path):
    def fn():
        idle_watch.note_due(90.0)
        idle_watch.note_due(30.0)
        idle_watch.note_due(60.0)

    GATE.run("k", fn, 1.0)
    assert GATE.run("k", fn, 29.0) is False
    stored = GATE._stored["k"].recording
    assert stored.due == 30.0


def test_dead_or_reused_pid_runs():
    _ALIVE[7] = 1000.0
    leg = Leg(pids=[(7, 1000.0)])
    GATE.run("k", leg, 1.0)
    GATE.run("k", leg, 2.0)
    assert leg.calls == 1
    _ALIVE[7] = 5000.0  # reused: alive, different birth
    GATE.run("k", leg, 3.0)
    assert leg.calls == 2
    _ALIVE[7] = 5000.0
    leg2 = Leg(pids=[(7, 5000.0)])
    GATE.run("j", leg2, 1.0)
    del _ALIVE[7]  # died
    GATE.run("j", leg2, 2.0)
    assert leg2.calls == 2


def test_raised_leg_runs_again_and_propagates(tmp_path):
    leg = Leg(reads=[_file(tmp_path)], raises=True)
    with pytest.raises(RuntimeError):
        GATE.run("k", leg, 1.0)
    with pytest.raises(RuntimeError):
        GATE.run("k", leg, 2.0)
    assert leg.calls == 2


def test_empty_watch_and_unknown_always_run(tmp_path):
    empty = Leg()
    GATE.run("e", empty, 1.0)
    GATE.run("e", empty, 2.0)
    assert empty.calls == 2
    unk = Leg(reads=[_file(tmp_path)], unknown=True)
    GATE.run("u", unk, 1.0)
    GATE.run("u", unk, 2.0)
    assert unk.calls == 2


def test_clock_going_backwards_runs(tmp_path):
    leg = Leg(reads=[_file(tmp_path)])
    GATE.run("k", leg, 100.0)
    GATE.run("k", leg, 50.0)
    assert leg.calls == 2


def test_recently_modified_path_runs_once_more_then_settles(tmp_path):
    p = tmp_path / "fresh"
    p.write_text("x")
    leg = Leg(reads=[str(p)])
    GATE.run("k", leg, 1.0)
    GATE.run("k", leg, 2.0)
    assert leg.calls == 2
    _old(p)
    GATE.run("k", leg, 3.0)  # signature changed by utime
    GATE.run("k", leg, 4.0)
    assert leg.calls == 3


def test_first_stat_in_a_run_wins(tmp_path):
    p = _file(tmp_path)

    def fn():
        idle_watch.note_path(p)
        with open(p, "w") as fh:
            fh.write("rewritten by the leg itself")
        _old(p)
        idle_watch.note_path(p)

    GATE.run("k", fn, 1.0)
    GATE.run("k", fn, 2.0)  # the leg's own write changed the signature: one more run
    GATE.run("k", fn, 3.0)
    stored = GATE._stored["k"].recording
    assert stored.paths[p] is not None


def test_notes_outside_a_run_do_nothing(tmp_path):
    idle_watch.note_path(_file(tmp_path))
    idle_watch.note_due(1.0)
    idle_watch.note_busy()
    idle_watch.note_unknown()
    idle_watch.note_pid(1)
    assert GATE._stored == {}


def test_nested_runs_pass_reads_up(tmp_path):
    p = _file(tmp_path)
    inner = Leg(reads=[p])

    def outer():
        GATE.run("inner", inner, 1.0)

    GATE.run("outer", outer, 1.0)
    assert p in GATE._stored["outer"].recording.paths
    (tmp_path / "a").write_text("changed!")
    _old(tmp_path / "a", 30)
    GATE.run("outer", outer, 2.0)
    assert inner.calls == 2


def test_recorder_is_thread_local(tmp_path):
    import threading

    p = _file(tmp_path)
    seen = []

    def other_thread():
        idle_watch.note_path(p)
        seen.append(GATE._current())

    def fn():
        t = threading.Thread(target=other_thread)
        t.start()
        t.join()
        idle_watch.note_path(p)

    GATE.run("k", fn, 1.0)
    assert seen == [None]


def test_retain_drops_unserved_keys(tmp_path):
    p = _file(tmp_path)
    GATE.run(("leg", "repoA"), Leg(reads=[p]), 1.0)
    GATE.run(("leg", "repoB"), Leg(reads=[p]), 1.0)
    GATE.retain(lambda k: k[1] == "repoA")
    assert list(GATE._stored) == [("leg", "repoA")]
