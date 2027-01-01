"""Tests for the pytest basetemp sweeper; every root is a tmp_path, never the real temp dir."""
from __future__ import annotations

import getpass
import os
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from coordinator_core.temp_layout import PYTEST_KEPT_MARKER
from coordinator_core.warm import pytest_basetemp_sweep as sw

NOW = 1_000_000_000.0
OLD = NOW - 7 * 3600
YOUNG = NOW - 600
DAY = 86400.0
DEAD_PID = 2_000_000_000


def _age(d, mtime):
    for child in d.iterdir():
        os.utime(child, (mtime, mtime))
    os.utime(d, (mtime, mtime))


def _mk(tmp_path, name, mtime, lock=None, files=3):
    root = tmp_path / f"pytest-of-{getpass.getuser()}"
    d = root / name
    (d / "sub").mkdir(parents=True)
    for i in range(files):
        (d / "sub" / f"f{i}").write_text("x")
    if lock is not None:
        (d / ".lock").write_text(str(lock))
    _age(d, mtime)
    return d


def _newer(tmp_path, count=3):
    """``count`` leftovers newer than OLD, filling the kept places."""
    return [_mk(tmp_path, f"pytest-{900 + i}", NOW - 2 * 3600 + i) for i in range(count)]


def _sweep(tmp_path, alive=lambda pid: False, **kw):
    sleeps = []
    kw.setdefault("proc_start", lambda pid: None)  # trap: the faked pids can name real processes of this box
    report = sw.sweep_once(
        temp_root=str(tmp_path), now=NOW, pid_alive=alive, sleep=sleeps.append, **kw
    )
    return report, sleeps


def _root(tmp_path):
    return tmp_path / f"pytest-of-{getpass.getuser()}"


def test_dead_lock_folder_goes_once_idle_for_the_grace_and_not_before(tmp_path):
    assert sw.MAX_AGE_SECS <= 3600
    idle = _mk(tmp_path, "pytest-1", NOW - sw.MAX_AGE_SECS - 1, lock=111)
    recent = _mk(tmp_path, "pytest-2", YOUNG, lock=222)
    report, _ = _sweep(tmp_path, keep_newest=0)
    assert not idle.exists() and recent.exists()
    assert report == {"removed": ["pytest-1"], "kept": 1, "failed": []}


def test_live_pid_folder_is_kept_at_any_age(tmp_path):
    live = _mk(tmp_path, "pytest-3", NOW - 30 * DAY, lock=333)
    _newer(tmp_path)
    dead = _mk(tmp_path, "pytest-4", OLD, lock=444)
    _sweep(tmp_path, alive=lambda pid: pid == 333)
    assert live.exists()
    assert not dead.exists()


@pytest.mark.parametrize(
    "scheme,token_of",
    [
        ("posix-ns", lambda secs: str(int(secs * 1e9))),
        ("win-filetime", lambda secs: str(int((secs + 11_644_473_600) * 1e7))),
    ],
)
def test_a_reused_pid_counts_as_dead_on_both_clocks(tmp_path, monkeypatch, scheme, token_of):
    monkeypatch.setattr(sw.run_scratch, "proc_start_scheme", lambda: scheme)
    written = OLD
    reused = _mk(tmp_path, "pytest-1", written, lock=111)
    original = _mk(tmp_path, "pytest-2", written, lock=222)
    rounded = _mk(tmp_path, "pytest-3", written, lock=333)
    unreadable = _mk(tmp_path, "pytest-4", written, lock=444)
    starts = {111: token_of(written + 600), 222: token_of(written - 1), 333: token_of(written + 1), 444: None}
    _sweep(tmp_path, alive=lambda pid: True, proc_start=starts.get, keep_newest=0)
    assert not reused.exists()
    assert original.exists() and rounded.exists() and unreadable.exists()


@pytest.mark.parametrize("lock", [None, "not-a-pid"])
def test_unlocked_folder_stays_while_recent_and_goes_when_old(tmp_path, lock):
    recent = _mk(tmp_path, "pytest-5", YOUNG, lock=lock)
    old = _mk(tmp_path, "pytest-6", OLD, lock=lock)
    _sweep(tmp_path, keep_newest=0)
    assert recent.exists() and not old.exists()


def test_a_change_inside_a_direct_child_keeps_a_dead_folder(tmp_path):
    d = _mk(tmp_path, "pytest-1", OLD, lock=111)
    os.utime(d / "sub", (NOW - 60, NOW - 60))
    _sweep(tmp_path, keep_newest=0)
    assert d.exists()


def test_newest_three_leftovers_stay_and_live_folders_use_no_place(tmp_path):
    dirs = [
        _mk(tmp_path, f"pytest-{i}", NOW - (10 - i) * DAY, lock=None if i % 2 else 100 + i)
        for i in range(5)
    ]
    live = [_mk(tmp_path, f"pytest-{i}", NOW - DAY, lock=333) for i in (7, 8, 9)]
    _sweep(tmp_path, alive=lambda pid: pid == 333)
    assert [d.exists() for d in dirs] == [False, False, True, True, True]
    assert all(d.exists() for d in live)


def test_a_cut_short_deletion_takes_no_place_and_is_finished_later(tmp_path, monkeypatch):
    kept = _newer(tmp_path)
    doomed = _mk(tmp_path, "pytest-1", OLD)

    def cut(*a, **k):
        raise OSError("interrupted")

    monkeypatch.setattr(sw, "_rmtree_bounded", cut)
    _sweep(tmp_path)
    monkeypatch.undo()
    assert not doomed.exists()
    assert len(list(_root(tmp_path).glob("reaping-pytest-1-*"))) == 1
    report, _ = _sweep(tmp_path)
    assert not list(_root(tmp_path).glob("reaping-*"))
    assert all(d.exists() for d in kept)
    assert report["kept"] == 3


@pytest.mark.parametrize("change", ["written", "locked"])
def test_state_is_read_again_just_before_a_folder_is_deleted(tmp_path, change):
    first = _mk(tmp_path, "pytest-2", OLD + 60)
    second = _mk(tmp_path, "pytest-1", OLD)

    def alive(pid):
        return pid == 333

    def during_first_deletion(_secs):
        if change == "written":
            os.utime(second / "sub", (NOW - 1, NOW - 1))
        else:
            (second / ".lock").write_text("333")

    sw.sweep_once(temp_root=str(tmp_path), now=NOW, pid_alive=alive, sleep=during_first_deletion, keep_newest=0)
    assert not first.exists()
    assert second.exists()


def test_pytest_garbage_folders_go_once_idle(tmp_path):
    old = _mk(tmp_path, "garbage-0a1b-2c3d", OLD)
    recent = _mk(tmp_path, "garbage-ffff", YOUNG)
    _sweep(tmp_path)
    assert not old.exists() and recent.exists()


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs a privilege on Windows")
def test_no_link_is_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("x")
    os.utime(outside, (OLD, OLD))
    d = _mk(tmp_path, "pytest-1", OLD)
    os.symlink(outside, d / "link")
    os.utime(d / "link", (OLD, OLD), follow_symlinks=False)
    os.utime(d, (OLD, OLD))
    os.symlink(outside, _root(tmp_path) / "pytest-2")
    _sweep(tmp_path, keep_newest=0)
    assert not d.exists()
    assert (outside / "precious").exists()


def test_start_sweeper_with_no_arguments_clears_dead_folders_and_keeps_the_rest(tmp_path, monkeypatch):
    from coordinator_core import quiet_window
    from coordinator_core.warm import breadcrumb

    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda *a, **k: tmp_path / "service" / "svc")
    monkeypatch.setattr(quiet_window, "held", lambda work, now=None: None)

    class OneSweep(threading.Event):
        def wait(self, timeout=None):
            if timeout:
                self.set()

    monkeypatch.setattr(sw, "threading", SimpleNamespace(Thread=threading.Thread, Event=OneSweep))
    monkeypatch.setattr(sw, "sweep_coordinator_roots", lambda **_kw: {"removed": [], "failed": []})

    now = time.time()
    dead = [_mk(temp, f"pytest-{i}", now - (10 - i) * DAY, lock=DEAD_PID) for i in range(5)]
    own_start = sw.run_scratch.proc_start(os.getpid())
    live = _mk(temp, "pytest-20", now - 20 * DAY, lock=os.getpid())
    if own_start:
        at = sw._start_epoch_secs(own_start) + 1
        os.utime(live / ".lock", (at, at))
    recent = _mk(temp, "pytest-21", now - 60)
    written = _mk(temp, "pytest-22", now - 20 * DAY, lock=DEAD_PID)
    os.utime(written / "sub", (now, now))

    sw.start_sweeper().join(timeout=30)

    assert [d.exists() for d in dead] == [False, False, False, False, True]
    assert live.exists() and recent.exists() and written.exists()


def test_non_basetemp_names_are_untouched(tmp_path):
    other = _mk(tmp_path, "keep-me", OLD)
    current = _mk(tmp_path, "pytest-current", OLD)
    _sweep(tmp_path, keep_newest=0)
    assert other.exists() and current.exists()


def test_deletes_pause_between_batches(tmp_path):
    _mk(tmp_path, "pytest-6", OLD, files=1)
    d = tmp_path / f"pytest-of-{getpass.getuser()}" / "pytest-6"
    for i in range(5):
        (d / f"extra{i}").write_text("x")
    _age(d, OLD)  # creating children bumped mtime; restore age
    _, sleeps = _sweep(tmp_path, batch_size=2, keep_newest=0)
    assert not d.exists()
    assert len(sleeps) >= 3


def test_missing_root_is_a_quiet_noop(tmp_path):
    report, _ = _sweep(tmp_path)
    assert report == {"removed": [], "kept": 0, "failed": []}


def test_failure_is_caught_and_reported(tmp_path, monkeypatch):
    d = _mk(tmp_path, "pytest-7", OLD)

    def boom(*a, **k):
        raise OSError("locked")

    monkeypatch.setattr(sw, "_rmtree_bounded", boom)
    other = _mk(tmp_path, "pytest-8", OLD, files=0)
    (other / "sub").rmdir()
    os.utime(other, (OLD, OLD))
    report, _ = _sweep(tmp_path, keep_newest=0)
    assert report["failed"] == ["pytest-7"]
    assert report["removed"] == ["pytest-8"]
    assert not d.exists() and list(_root(tmp_path).glob("reaping-pytest-7-*"))


def test_loop_sweeps_at_start_then_waits_interval(tmp_path, monkeypatch):
    calls = []
    stop = threading.Event()

    def fake_sweep(**kw):
        calls.append(kw)
        stop.set()
        return {"removed": [], "kept": 0, "failed": []}

    monkeypatch.setattr(sw, "sweep_once", fake_sweep)
    sw.sweep_loop(stop=stop, interval_secs=3600, temp_root=str(tmp_path))
    assert len(calls) == 1


# --- coordinator-root sweep: the writers measured into <temp>/coordinator ---


def _touch(path, mtime, *, is_dir=False):
    if is_dir:
        (path / "sub").mkdir(parents=True)
        (path / "sub" / "f").write_text("x")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    os.utime(path, (mtime, mtime))
    return path


def _coord(tmp_path, alive=lambda pid: False, **kw):
    return sw.sweep_coordinator_roots(
        temp_root=str(tmp_path), now=NOW, pid_alive=alive, sleep=lambda s: None, **kw
    )


def test_fleet_session_files_older_than_a_week_are_reaped(tmp_path):
    fleet = tmp_path / "coordinator" / "_fleet"
    old = _touch(fleet / "workflow-stopped-abc", NOW - 8 * DAY)
    old_hook = _touch(fleet / "advisory-hook-state-s1.json", NOW - 8 * DAY)
    young = _touch(fleet / "workflow-stopped-def", NOW - 1 * DAY)
    foreign = _touch(fleet / "somebody-elses-file", NOW - 30 * DAY)
    report = _coord(tmp_path)
    assert not old.exists() and not old_hook.exists()
    assert young.exists() and foreign.exists()
    assert len(report["removed"]) == 2


def test_publish_engine_keeps_newest_two_and_drops_old(tmp_path):
    engine = tmp_path / "coordinator" / "_fleet" / "agent-klabauter-publish-engine"
    shas = [f"{i:040x}" for i in range(12)]
    for i, sha in enumerate(shas):  # i=0 newest, all older than the surplus grace
        _touch(engine / sha, NOW - 3 * 3600 - i * 60, is_dir=True)
    ancient = _touch(engine / ("f" * 40), NOW - 3 * DAY, is_dir=True)
    _coord(tmp_path)
    kept = sorted(p.name for p in engine.iterdir())
    assert kept == sorted(shas[:2])
    assert not ancient.exists()


def test_every_keep_latest_writer_holds_two_after_one_sweep(tmp_path):
    from coordinator_core.temp_layout import COORDINATOR_ROOT_WRITERS, SCOPE_FLEET

    fleet = tmp_path / "coordinator" / "_fleet"
    repo = tmp_path / "coordinator" / "somerepo"
    holders = {}
    for w in COORDINATOR_ROOT_WRITERS:
        if w.keep_latest is None or w.owner == "lease" or w.name == "publish-shadow-store":
            continue
        parent = w.directory(fleet if w.scope == SCOPE_FLEET else repo)
        stem = w.prefixes[0] if w.prefixes else "m-"
        for i in range(5):
            _touch(parent / f"{stem}{i}", NOW - 3 * 3600 - i * 60, is_dir=True)
        holders[w.name] = (parent, w)
    _coord(tmp_path)
    assert holders
    for name, (parent, w) in holders.items():
        left = [p for p in parent.iterdir() if w.matches(p.name)]
        assert len(left) == w.keep_latest, name


def _shadow_entry(store, name, marker_mtime, *, dir_mtime=None):
    entry = store / name
    entry.mkdir(parents=True)
    (entry / "tree.txt").write_text("x")
    if marker_mtime is not None:
        marker = entry / ".complete"
        marker.write_text(name)
        os.utime(marker, (marker_mtime, marker_mtime))
    stamp = dir_mtime if dir_mtime is not None else marker_mtime
    os.utime(entry, (stamp, stamp))
    return entry


def test_publish_shadow_store_reaps_only_the_stale_entry(tmp_path):
    store = tmp_path / "coordinator" / "somerepo" / "publish-shadow-store"
    stale = _shadow_entry(store, "a" * 16, NOW - 3 * DAY)
    newest = _shadow_entry(store, "b" * 16, NOW - 600)
    in_flight = _shadow_entry(store, "c" * 16, None, dir_mtime=NOW - 10)
    live_doomed = _shadow_entry(store, f"{'d' * 16}.deleting-4242", None, dir_mtime=NOW - 3 * DAY)
    report = _coord(tmp_path, alive=lambda pid: pid == 4242)
    assert not stale.exists()
    assert newest.exists() and in_flight.exists() and live_doomed.exists()
    assert report["removed"] == [str(stale)] and report["failed"] == []


def test_publish_shadow_store_still_refuses_leased_abandoned_and_dead_doomed(tmp_path):
    store = tmp_path / "coordinator" / "somerepo" / "publish-shadow-store"
    newest = _shadow_entry(store, "a" * 16, NOW - 60)
    leased = _shadow_entry(store, "b" * 16, NOW - 3 * 3600)
    abandoned = _shadow_entry(store, "c" * 16, None, dir_mtime=NOW - 2 * 3600)
    dead_doomed = _shadow_entry(store, f"{'d' * 16}.deleting-4243", None, dir_mtime=NOW - 60)
    _coord(tmp_path)
    assert newest.exists() and leased.exists()
    assert not abandoned.exists() and not dead_doomed.exists()


def test_publish_shadow_store_keeps_a_sole_stale_complete_entry(tmp_path):
    store = tmp_path / "coordinator" / "somerepo" / "publish-shadow-store"
    sole = _shadow_entry(store, "a" * 16, NOW - 3 * DAY)
    report = _coord(tmp_path)
    assert sole.exists()
    assert report["removed"] == [] and report["failed"] == []


def test_size_bound_evicts_dead_owned_oldest_first_and_spares_live_and_kept(tmp_path):
    pytest_dir = tmp_path / "coordinator" / "repoA" / "pytest"
    big = b"x" * 1000
    live = _touch(pytest_dir / "4242-bbbbbb", NOW - 5 * DAY, is_dir=True)
    kept = _touch(pytest_dir / "kept-1", NOW - 2 * DAY, is_dir=True)
    (kept / PYTEST_KEPT_MARKER).write_text("")
    os.utime(kept, (NOW - 2 * DAY, NOW - 2 * DAY))
    older = _touch(pytest_dir / "warp-older", NOW - 1800, is_dir=True)
    newer = _touch(pytest_dir / "warp-newer", NOW - 600, is_dir=True)
    for d in (live, kept, older, newer):
        (d / "sub" / "blob").write_bytes(big)
    _coord(tmp_path, alive=lambda pid: pid == 4242, size_budget_bytes=3100)
    assert live.exists() and kept.exists()
    assert not older.exists() and newer.exists()


def test_size_bound_unset_budget_leaves_survivors_when_under(tmp_path):
    d = _touch(tmp_path / "coordinator" / "repoA" / "pytest" / "warp-x", NOW - 60, is_dir=True)
    _coord(tmp_path, size_budget_bytes=10**9)
    assert d.exists()


def test_size_walk_runs_once_per_survivor(tmp_path, monkeypatch):
    mirror = tmp_path / "coordinator" / "somerepo" / "clean-mirror"
    for i in range(2):
        _touch(mirror / f"m{i}", NOW - 3600, is_dir=True)
    calls = []
    real = sw._tree_bytes
    monkeypatch.setattr(sw, "_tree_bytes", lambda p, e: calls.append(p) or real(p, e))
    _coord(tmp_path, size_budget_bytes=1)
    assert len(calls) == len(set(calls)) == 2


def test_coordinator_root_budget_reads_the_settings_key():
    assert sw.coordinator_root_budget_bytes(lambda k: "3") == 3 * sw.GIB
    assert sw.coordinator_root_budget_bytes(lambda k: None) == sw.DEFAULT_COORDINATOR_ROOT_GIB * sw.GIB
    assert sw.KEY_COORDINATOR_ROOT_GIB == "temp_budget.coordinator_root_gib"


def test_publish_engine_surplus_inside_grace_is_kept(tmp_path):
    engine = tmp_path / "coordinator" / "_fleet" / "agent-klabauter-publish-engine"
    for i in range(10):
        _touch(engine / f"{i:040x}", NOW - 60 - i, is_dir=True)
    _coord(tmp_path)
    assert len(list(engine.iterdir())) == 10


def test_fleet_cache_dirs_age_out_after_a_day(tmp_path):
    fleet = tmp_path / "coordinator" / "_fleet"
    old_inject = _touch(fleet / "agent-klabauter-publish-inject-ab", NOW - 2 * DAY, is_dir=True)
    old_tmp = _touch(fleet / "tmpabcd1234", NOW - 2 * DAY, is_dir=True)
    young_inject = _touch(fleet / "agent-klabauter-publish-inject-cd", NOW - 3600, is_dir=True)
    unrelated = _touch(fleet / "tmp-not-a-mkdtemp", NOW - 9 * DAY, is_dir=True)
    _coord(tmp_path)
    assert not old_inject.exists() and not old_tmp.exists()
    assert young_inject.exists() and unrelated.exists()


def test_clone_keyed_pytest_basetemps_follow_pid_and_age_rules(tmp_path):
    pytest_dir = tmp_path / "coordinator" / "deadbeefclone" / "pytest"
    dead = _touch(pytest_dir / f"{DEAD_PID}-aaaaaa", NOW - 2 * 3600, is_dir=True)
    live = _touch(pytest_dir / "4242-bbbbbb", NOW - 5 * DAY, is_dir=True)
    fresh_dead = _touch(pytest_dir / f"{DEAD_PID}-cccccc", NOW - 60, is_dir=True)
    named_old = _touch(pytest_dir / "ask-explicit", NOW - 2 * DAY, is_dir=True)
    named_young = _touch(pytest_dir / "warp-explicit", NOW - 3600, is_dir=True)
    kept_young = _touch(pytest_dir / "kept-1", NOW - 2 * DAY, is_dir=True)
    (kept_young / PYTEST_KEPT_MARKER).write_text("")
    os.utime(kept_young, (NOW - 2 * DAY, NOW - 2 * DAY))
    kept_old = _touch(pytest_dir / "kept-2", NOW - 8 * DAY, is_dir=True)
    (kept_old / PYTEST_KEPT_MARKER).write_text("")
    os.utime(kept_old, (NOW - 8 * DAY, NOW - 8 * DAY))
    _coord(tmp_path, alive=lambda pid: pid == 4242)
    assert not dead.exists() and not named_old.exists() and not kept_old.exists()
    assert live.exists() and fresh_dead.exists()
    assert named_young.exists() and kept_young.exists()


def test_clean_mirror_entries_age_out_per_repo(tmp_path):
    mirror = tmp_path / "coordinator" / "somerepo" / "clean-mirror"
    old = _touch(mirror / "m1", NOW - 2 * DAY, is_dir=True)
    young = _touch(mirror / "m2", NOW - 3600, is_dir=True)
    _coord(tmp_path)
    assert not old.exists() and young.exists()


def test_dead_owner_run_temp_is_reaped_for_every_clone(tmp_path):
    run_temp = tmp_path / "coordinator" / "cloneXYZ" / "run-temp"
    dead = _touch(run_temp / f"{DEAD_PID}-abcdef-x", NOW, is_dir=True)
    _coord(tmp_path)
    assert not dead.exists()


def test_tick_budget_stops_and_resumes_next_tick(tmp_path):
    fleet = tmp_path / "coordinator" / "_fleet"
    for i in range(5):
        _touch(fleet / f"workflow-stopped-{i}", NOW - 9 * DAY)
    spent = sw.sweep_coordinator_roots(
        temp_root=str(tmp_path), now=NOW, pid_alive=lambda p: False,
        sleep=lambda s: None, budget_secs=-1.0,
    )
    assert spent["removed"] == [] and len(list(fleet.iterdir())) == 5
    _coord(tmp_path)
    assert list(fleet.iterdir()) == []


def test_loop_also_sweeps_the_coordinator_root(tmp_path):
    old = _touch(tmp_path / "coordinator" / "_fleet" / "workflow-stopped-z", 1.0)
    stop = threading.Event()
    stop.wait = lambda *_a, **_k: stop.set()
    sw.sweep_loop(stop=stop, temp_root=str(tmp_path), sleep=lambda s: None, pid_alive=lambda p: False)
    assert not old.exists()


def test_missing_coordinator_root_is_a_quiet_noop(tmp_path):
    assert _coord(tmp_path) == {"removed": [], "failed": []}


def test_expiry_inside_one_big_tree_stops_midway_keeps_age_and_resumes(tmp_path):
    tree = tmp_path / "coordinator" / "cloneBIG" / "clean-mirror" / "m1"
    for d in range(4):
        for f in range(5):
            (tree / f"d{d}" / f"f{f}").parent.mkdir(parents=True, exist_ok=True)
            (tree / f"d{d}" / f"f{f}").write_text("x")
    os.utime(tree, (NOW - 2 * DAY, NOW - 2 * DAY))
    calls = {"n": 0}

    def expired() -> bool:
        calls["n"] += 1
        return calls["n"] > 6

    sw._remove_in_batches(tree, batch_size=8, pause_secs=0, sleep=lambda s: None, expired=expired)
    left = sum(1 for _ in tree.rglob("*"))
    assert tree.exists() and 0 < left < 24
    assert abs(tree.stat().st_mtime - (NOW - 2 * DAY)) < 2
    _coord(tmp_path)
    assert not tree.exists()


def test_tombstoned_runs_are_removed_at_any_age_and_never_sized(tmp_path, monkeypatch):
    reap = tmp_path / "coordinator" / "repo-1" / "pytest" / ".reap"
    for name in ("111-aaaaaa", "222-bbbbbb.18f"):
        (reap / name / "deep").mkdir(parents=True)
        (reap / name / "deep" / "f").write_text("x")
    sized = []
    monkeypatch.setattr(sw, "_tree_bytes", lambda path, expired: sized.append(path) or 0)
    sw.sweep_coordinator_roots(
        temp_root=str(tmp_path), pid_alive=lambda p: True, sleep=lambda s: None, size_budget_bytes=1
    )
    assert list(reap.iterdir()) == [] and sized == []


def test_a_restarted_supervisor_waits_out_the_interval_of_the_last_sweep(tmp_path, monkeypatch):
    stamp = tmp_path / "svc" / "sweep.stamp"
    sweeps, waits = [], []
    monkeypatch.setattr(sw, "sweep_once", lambda **kw: sweeps.append(1) or {"removed": [], "failed": [], "kept": 0})
    monkeypatch.setattr(sw, "sweep_coordinator_roots", lambda **kw: {"removed": [], "failed": []})

    class Stop:
        def __init__(self, after):
            self.after = after

        def is_set(self):
            return len(waits) >= self.after

        def wait(self, secs):
            waits.append(secs)

    sw.sweep_loop(stop=Stop(2), interval_secs=3600, stamp=stamp)
    assert len(sweeps) == 1 and waits == [0.0, 3600] and stamp.is_file()

    waits.clear()
    sw.sweep_loop(stop=Stop(1), interval_secs=3600, stamp=stamp)
    assert len(sweeps) == 1 and 3500 < waits[0] <= 3600

    os.utime(stamp, (OLD, OLD))
    waits.clear()
    sw.sweep_loop(stop=Stop(2), interval_secs=3600, stamp=stamp)
    assert len(sweeps) == 2 and waits[0] == 0.0


def test_an_open_quiet_window_skips_the_sweep_marks_no_stamp_and_rechecks_within_a_minute(tmp_path, monkeypatch):
    from coordinator_core import quiet_window

    state = {"open": True}
    monkeypatch.setattr(quiet_window, "held", lambda work, now=None: "held" if state["open"] else None)
    sweeps: list = []
    monkeypatch.setattr(sw, "sweep_once", lambda **kw: sweeps.append(1) or {"removed": [], "failed": [], "kept": 0})
    monkeypatch.setattr(sw, "sweep_coordinator_roots", lambda **kw: {"removed": [], "failed": []})
    waits: list = []

    class Stop:
        def __init__(self, after):
            self.after = after

        def is_set(self):
            return len(waits) >= self.after

        def wait(self, secs):
            waits.append(secs)
            if len(waits) == 2:
                state["open"] = False

    stamp = tmp_path / "stamp"
    sw.sweep_loop(stop=Stop(3), interval_secs=3600, stamp=stamp)
    assert waits[0] == 0.0 and waits[1] == sw.QUIET_WINDOW_RECHECK_SECS
    assert len(sweeps) == 1 and stamp.is_file()
