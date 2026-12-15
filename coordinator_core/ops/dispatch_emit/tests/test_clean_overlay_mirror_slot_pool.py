"""The clean-mirror slot pool: one slot per holding process (re-entrant on its thread), a dead or reused-pid holder's slot reclaimed onto a new generation on acquire, a live holder named in `MirrorBusy.holders`, and a no-wait free probe."""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest

from coordinator_core.locked_write import held_lock
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REPO_ROOT = Path(__file__).resolve().parents[4]
_CHILD = """
import os, sys, tempfile
sys.path.insert(0, sys.argv[1])
systemp, root, slots = sys.argv[2], sys.argv[3], int(sys.argv[4])
recorded_pid = int(sys.argv[5]) if len(sys.argv) > 5 else 0
tempfile.gettempdir = lambda: systemp
from pathlib import Path
from coordinator_core.locked_write import held_lock
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
cov.MIRROR_SLOTS = slots
cov.MIRROR_WAIT_S = 0.0
if recorded_pid:
    label = cov._stamped("leg")
    real_getpid = os.getpid
    os.getpid = lambda: recorded_pid
    with held_lock(cov.mirror_root(Path(root), 0), timeout=0, holder_label=label):
        os.getpid = real_getpid
        print(cov.mirror_root(Path(root), 0), flush=True)
        sys.stdin.readline()
else:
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
def _leg(root, tmp_path, slots=None, recorded_pid=None):
    """A separate process holding one slot of `root`'s pool until the scope exits (or it is killed); yields (process, slot holder).
    With `recorded_pid` it holds slot 0's OS lock under a holder record naming that pid instead of its own."""
    argv = [sys.executable, "-c", _CHILD, str(_REPO_ROOT), str(tmp_path / "systemp"), str(root), str(slots or cov.MIRROR_SLOTS)]
    if recorded_pid:
        argv.append(str(recorded_pid))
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
    """Another thread of this process taking a slot of `root`'s pool for the scope; yields its slot holder."""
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


def _exited_pid():
    child = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    child.wait(60)
    return child.pid


def test_two_concurrent_legs_each_hold_a_distinct_slot(root, tmp_path):
    with _leg(root, tmp_path) as (_a, first), _leg(root, tmp_path) as (_b, second):
        assert first != second
        pool = {cov.mirror_root(root, n) for n in range(cov.MIRROR_SLOTS)}
        assert {first, second} <= pool
        assert cov.mirror_slot_free(root)
        with cov._mirror_lock(root) as third:
            assert third not in (first, second)


def test_a_nested_lock_in_a_holding_thread_yields_the_same_slot(root):
    with cov._mirror_lock(root, "leg") as outer:
        with cov._mirror_lock(root, "leg") as inner:
            assert inner == outer
        with cov._mirror_lock(root, "leg") as again:
            assert again == outer


def test_a_second_thread_of_a_holding_process_never_takes_another_slot(root):
    with cov._mirror_lock(root) as mine:
        with pytest.raises(cov.MirrorBusy, match="already holds its one slot") as err:
            with _thread_slot(root):
                pass
        assert err.value.holders[0]["pid"] == os.getpid()
        held = [cov.mirror_root(root, n) for n in range(cov.MIRROR_SLOTS) if cov.mirror_root(root, n) != mine]
        with ExitStack() as stack:
            for other in held:
                stack.enter_context(held_lock(other, timeout=0, holder_label="probe"))


def test_a_waiting_thread_takes_the_process_slot_once_its_holder_releases(root, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_WAIT_S", 30.0)
    got = {}
    with cov._mirror_lock(root) as mine:
        thread = threading.Thread(target=lambda: got.setdefault("slot", _enter(root)))
        thread.start()
        time.sleep(0.2)
        assert "slot" not in got
    thread.join(60)
    assert got["slot"] == mine


def _enter(root):
    with cov._mirror_lock(root) as mroot:
        return mroot


def test_the_slot_is_released_on_the_outermost_exit_only(root, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    with cov._mirror_lock(root):
        with cov._mirror_lock(root):
            pass
        assert not cov.mirror_slot_free(root)
    assert cov.mirror_slot_free(root)
    with cov._mirror_lock(root):
        pass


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


def test_a_held_slot_whose_pid_was_reused_is_reclaimed_on_a_new_generation(root, monkeypatch, capsys):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    slot = cov.mirror_root(root, 0)
    with held_lock(slot, timeout=0, holder_label="leg start=not-this-process"):
        with cov._mirror_lock(root) as taken:
            assert taken != slot and taken == cov.mirror_root(root, 0)
            assert taken.name.endswith(".g1")
        err = capsys.readouterr().err
        assert "reclaimed slot 0" in err and "was reused" in err
        assert cov.mirror_slot_free(root)


def test_a_held_slot_with_a_matching_holder_is_not_reclaimed_and_is_named(root, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    slot = cov.mirror_root(root, 0)
    with held_lock(slot, timeout=0, holder_label=cov._stamped("leg")):
        with pytest.raises(cov.MirrorBusy) as err:
            with cov._mirror_lock(root):
                pass
        assert not cov.mirror_slot_free(root)
    assert cov.mirror_root(root, 0) == slot
    assert "reused" not in str(err.value) and "dead" not in str(err.value)
    assert [(h["slot"], h["pid"], h["holder"]) for h in err.value.holders] == [(0, os.getpid(), "leg")]
    assert f"pid {os.getpid()}" in str(err.value)
    assert err.value.holders[0]["acquired_at"]


def test_a_held_slot_whose_recorded_pid_is_dead_is_reclaimed_on_that_call(root, tmp_path, monkeypatch, capsys):
    """The dead-pid holder file: a live helper holds the slot's OS lock under a record naming an exited pid, and the
    sidecar replacement `held_lock` attempts is refused (an inheritor's open handle), so only the pool can free it."""
    from coordinator_core import locked_write

    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    monkeypatch.setattr(locked_write, "_reclaim_dead_holder", lambda *_a, **_k: ("sidecar unlink refused", False))
    dead = _exited_pid()
    with _leg(root, tmp_path, slots=1, recorded_pid=dead) as (helper, slot):
        assert helper.poll() is None
        with pytest.raises(locked_write.LockTimeout) as held:
            with held_lock(slot, timeout=0, holder_label="probe"):
                pass
        assert held.value.holder["pid"] == dead
        assert cov.mirror_slot_free(root)
        with cov._mirror_lock(root) as taken:
            assert taken != slot and taken.name.endswith(".g1")
        assert f"pid {dead} is dead" in capsys.readouterr().err
        assert cov.mirror_root(root, 0) == taken


def test_a_held_slot_whose_recorded_pid_is_dead_is_taken_without_busy_when_the_sidecar_can_be_replaced(root, tmp_path, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 1)
    with _leg(root, tmp_path, slots=1, recorded_pid=_exited_pid()) as (helper, slot):
        assert helper.poll() is None
        with cov._mirror_lock(root) as taken:
            assert taken == slot


def test_a_superseded_generation_is_left_while_held_and_reaped_once_free(root):
    old = cov.mirror_root(root, 0)
    old.mkdir(parents=True)
    (old / "marker").write_text("x", encoding="utf-8")
    with held_lock(old, timeout=0, holder_label="inheritor"):
        fresh = cov._advance_generation(root, 0, 0)
        assert fresh != old and fresh == cov.mirror_root(root, 0)
        cov._reap_old_generations(root, 0)
        assert (old / "marker").is_file()
    cov._reap_old_generations(root, 0)
    assert not old.exists()


def test_the_generation_never_moves_backwards(root):
    first = cov._advance_generation(root, 0, 0)
    again = cov._advance_generation(root, 0, 0)
    assert first == again and first.name.endswith(".g1")
    assert cov._advance_generation(root, 0, 1).name.endswith(".g2")


def test_holder_gap_reads_a_live_matching_stamp_as_no_gap_and_a_mismatch_as_reuse():
    assert cov._holder_gap(None) == ""
    live = {"pid": os.getpid(), "holder": cov._stamped("leg")}
    assert cov._holder_gap(live) == ""
    assert "reused" in cov._holder_gap({"pid": os.getpid(), "holder": "leg start=0"})
    assert cov._holder_gap({"pid": os.getpid(), "holder": "leg"}) == ""
    assert "dead" in cov._holder_gap({"pid": _exited_pid(), "holder": "leg"})


def test_the_leg_module_acquires_its_mirror_from_one_thread():
    source = (_REPO_ROOT / "coordinator_core" / "ops" / "test_leg_run.py").read_text(encoding="utf-8")
    started = []
    for node in ast.walk(ast.parse(source)):
        mods = []
        if isinstance(node, ast.Import):
            mods = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods = [node.module]
        started.extend(name for name in mods if name == "threading" or name.startswith("concurrent."))
    assert started == []


def test_mirror_slot_free_is_true_with_a_free_slot_and_false_when_every_live_slot_is_held(root, monkeypatch):
    monkeypatch.setattr(cov, "MIRROR_SLOTS", 2)
    assert cov.mirror_slot_free(root)
    with held_lock(cov.mirror_root(root, 0), timeout=0, holder_label=cov._stamped("peer")):
        assert cov.mirror_slot_free(root)
        with held_lock(cov.mirror_root(root, 1), timeout=0, holder_label=cov._stamped("peer")):
            assert not cov.mirror_slot_free(root)
    assert cov.mirror_slot_free(root)
