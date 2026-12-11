"""The clean-mirror slot pool: one slot per holding thread (re-entrant), a dead holder's slot reclaimed on acquire, a reused-pid holder named and never broken, and a no-wait free probe."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.locked_write import held_lock
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REPO_ROOT = Path(__file__).resolve().parents[4]
_CHILD = """
import sys, tempfile
sys.path.insert(0, sys.argv[1])
systemp, root, slots = sys.argv[2], sys.argv[3], int(sys.argv[4])
tempfile.gettempdir = lambda: systemp
from pathlib import Path
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
cov.MIRROR_SLOTS = slots
cov.MIRROR_WAIT_S = 0.0
with cov._mirror_lock(Path(root), "leg") as mroot:
    print(mroot, flush=True)
    sys.stdin.readline()
"""


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setattr(cov, "MIRROR_WAIT_S", 0.0)
    monkeypatch.setattr(cov, "MIRROR_POLL_S", 0.01)


@pytest.fixture
def root(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


@contextmanager
def _leg(root, tmp_path, slots=None):
    """A separate process holding one slot of `root`'s pool until the scope exits (or it is killed); yields (process, slot holder)."""
    argv = [sys.executable, "-c", _CHILD, str(_REPO_ROOT), str(tmp_path / "systemp"), str(root), str(slots or cov.MIRROR_SLOTS)]
    proc = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        line = proc.stdout.readline().strip()
        assert line, "the leg process took no slot"
        yield proc, Path(line)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(30)
        proc.stdin.close()
        proc.stdout.close()


@contextmanager
def _thread_slot(root, label="peer"):
    """Another thread of this process holding one slot of `root`'s pool for the scope; yields its slot holder."""
    taken, release, out = threading.Event(), threading.Event(), {}

    def run():
        try:
            with cov._mirror_lock(root, label) as mroot:
                out["slot"] = mroot
                taken.set()
                release.wait(60)
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc
            taken.set()

    thread = threading.Thread(target=run)
    thread.start()
    assert taken.wait(60)
    if "error" in out:
        thread.join(60)
        raise out["error"]
    try:
        yield out["slot"]
    finally:
        release.set()
        thread.join(60)


def test_two_concurrent_legs_each_hold_a_distinct_slot(root, tmp_path):
    with _leg(root, tmp_path) as (_a, first), _leg(root, tmp_path) as (_b, second):
        assert first != second
        pool = {cov.mirror_root(root, n) for n in range(cov.MIRROR_SLOTS)}
        assert {first, second} <= pool
        assert cov.mirror_slot_free(root)
        with cov._mirror_lock(root) as third:
            assert third not in (first, second)


def test_a_nested_lock_in_a_holding_thread_yields_the_same_slot_and_leaves_the_rest_free(root):
    with cov._mirror_lock(root, "leg") as outer:
        with cov._mirror_lock(root, "leg") as inner:
            assert inner == outer
        with _thread_slot(root) as a, _thread_slot(root) as b, _thread_slot(root) as c:
            assert len({outer, a, b, c}) == cov.MIRROR_SLOTS
            with pytest.raises(cov.MirrorBusy):
                with _thread_slot(root):
                    pass


def test_the_slot_is_released_on_the_outermost_exit_only(root, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    with cov._mirror_lock(root):
        with cov._mirror_lock(root):
            pass
        assert not cov.mirror_slot_free(root)
    assert cov.mirror_slot_free(root)
    with cov._mirror_lock(root):
        pass


def test_two_threads_never_share_a_slot(root):
    with cov._mirror_lock(root) as mine:
        with _thread_slot(root) as theirs:
            assert theirs != mine


def test_a_slot_whose_holder_process_was_killed_is_reclaimed_without_waiting(root, tmp_path, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    with _leg(root, tmp_path, slots=1) as (proc, slot):
        with pytest.raises(cov.MirrorBusy):
            with cov._mirror_lock(root):
                pass
        proc.kill()
        proc.wait(30)
        started = time.monotonic()
        with cov._mirror_lock(root) as taken:
            assert taken == slot
        assert time.monotonic() - started < 5


def test_a_held_slot_whose_pid_was_reused_is_named_in_the_busy_message_and_never_broken(root, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    slot = cov.mirror_root(root, 0)
    with held_lock(slot, timeout=0, holder_label="leg start=not-this-process"):
        with pytest.raises(cov.MirrorBusy, match=r"busy.*slot.*reused"):
            with cov._mirror_lock(root):
                pass
        assert not cov.mirror_slot_free(root)


def test_a_held_slot_with_a_matching_holder_is_not_flagged(root, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    with held_lock(cov.mirror_root(root, 0), timeout=0, holder_label=cov._stamped("leg")):
        with pytest.raises(cov.MirrorBusy) as err:
            with cov._mirror_lock(root):
                pass
    assert "reused" not in str(err.value) and "dead" not in str(err.value)


def test_a_held_slot_whose_recorded_pid_is_dead_is_named_and_never_broken(root, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    monkeypatch.setattr(run_scratch, "pid_alive", lambda pid: False)
    with held_lock(cov.mirror_root(root, 0), timeout=0, holder_label=cov._stamped("leg")):
        with pytest.raises(cov.MirrorBusy, match="dead yet the slot is held"):
            with cov._mirror_lock(root):
                pass


def test_holder_gap_reads_a_live_matching_stamp_as_no_gap_and_a_mismatch_as_reuse():
    assert cov._holder_gap(None) == ""
    live = {"pid": os.getpid(), "holder": cov._stamped("leg")}
    assert cov._holder_gap(live) == ""
    assert "reused" in cov._holder_gap({"pid": os.getpid(), "holder": "leg start=0"})
    assert cov._holder_gap({"pid": os.getpid(), "holder": "leg"}) == ""


def test_mirror_slot_free_is_true_with_a_free_slot_and_false_when_every_slot_is_held(root, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 2)
    assert cov.mirror_slot_free(root)
    with _thread_slot(root):
        assert cov.mirror_slot_free(root)
        with _thread_slot(root):
            assert not cov.mirror_slot_free(root)
    assert cov.mirror_slot_free(root)
