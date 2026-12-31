"""Guard tests G5-G8 for the cross-repo pytest basetemp sweep."""

from __future__ import annotations

import json
import os
import tempfile
import time

import pytest

from coordinator_core import temp_layout
from coordinator_core.group_em import session_registry
from coordinator_core.ops import deletion_log
from coordinator_core.ops.fleet import pytest_basetemp_sweep as sweep
from coordinator_core.temp_layout import FLEET_DIRNAME, PYTEST_KEPT_MARKER
from pathlib import Path

_OLD = time.time() - 10 * 3600.0


@pytest.fixture
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "Temp"
    base.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(base))
    monkeypatch.setattr(sweep, "pytest_sweep_roots", lambda: [base / "coordinator"])
    return base / "coordinator"


@pytest.fixture
def registry(tmp_path: Path) -> Path:
    d = tmp_path / "registry"
    d.mkdir()
    return d


@pytest.fixture
def dead_pid() -> int:
    """A pid the OS reports dead, probed without spawning (the spawn ratchet admits no new spawning tests)."""
    for pid in range(4_000_000, 3_000_000, -7):
        if not session_registry.pid_alive(pid):
            return pid
    raise AssertionError("no dead pid found")


def _mk(path, files=("a.txt",)):
    path.mkdir(parents=True)
    for name in files:
        (path / name).write_text("x")
    for p in [*path.rglob("*"), path]:
        os.utime(p, (_OLD, _OLD))
    return path


@pytest.fixture
def keep_no_partials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "partial_keep", lambda: 0)


def test_g5_deletes_dead_pid_dirs_across_repos(temp, registry, dead_pid, keep_no_partials) -> None:
    a = _mk(temp / "repo-a" / "pytest" / f"{dead_pid}-a1b2c3")
    b = _mk(temp / "repo-b" / "pytest" / f"{dead_pid}-d4e5f6")
    recs = sweep.sweep_dead_runs(registry_dir=registry)
    assert not a.exists() and not b.exists()
    assert sorted(r["action"] for r in recs) == ["deleted", "deleted"]


def test_g6_never_deletes_live_or_own_pid(
    temp, registry, dead_pid, keep_no_partials, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real foreign pid cannot be probed here: the conftest os.kill tripwire refuses
    # signalling outside the test's process tree, so liveness of "another" pid is stubbed.
    live_pid = dead_pid - 1
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == live_pid)
    own = _mk(temp / "repo" / "pytest" / f"{os.getpid()}-a1b2c3")
    live = _mk(temp / "repo" / "pytest" / f"{live_pid}-a1b2c3")
    dead = _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3")
    sweep.sweep_dead_runs(registry_dir=registry)
    assert not dead.exists()
    assert own.exists() and live.exists()


def test_g7_leaves_marked_unparsable_and_fleet(temp, registry, dead_pid, keep_no_partials) -> None:
    marked = _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3", files=(PYTEST_KEPT_MARKER,))
    odd = _mk(temp / "repo" / "pytest" / "abc-a1b2c3")
    fleet = _mk(temp / FLEET_DIRNAME / "pytest" / f"{dead_pid}-a1b2c3")
    dead = _mk(temp / "repo" / "pytest" / f"{dead_pid}-d4e5f6")
    sweep.sweep_dead_runs(registry_dir=registry)
    assert not dead.exists()
    assert marked.exists() and odd.exists() and fleet.exists()


def test_g8_dry_run_deletes_nothing_and_prints_would_delete(
    temp, dead_pid, keep_no_partials, capsys: pytest.CaptureFixture[str]
) -> None:
    run = _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3")
    assert sweep.main(["--dry-run"]) == 0
    assert run.exists()
    recs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["action"] for r in recs] == ["would-delete"]


def _tree(run, dirs=3, files=4):
    for d in range(dirs):
        (run / f"d{d}").mkdir(parents=True)
        for f in range(files):
            (run / f"d{d}" / f"f{f}.txt").write_text("x")
    return run


def test_tombstone_renames_dead_runs_without_a_walk(temp, dead_pid, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    def boom(*_a, **_k):
        raise AssertionError("recursive walk on the rename leg")

    run = _tree(_mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3"))
    with monkeypatch.context() as m:
        m.setattr(os, "walk", boom)
        m.setattr(shutil, "rmtree", boom)
        assert sweep.tombstone_dead_runs() == 1
    assert not run.exists()
    assert (temp / "repo" / "pytest" / ".reap" / run.name / "d0" / "f0.txt").exists()


def test_tombstone_spares_live_own_marked_fresh_unparsable_and_fleet(temp, dead_pid, monkeypatch: pytest.MonkeyPatch) -> None:
    live_pid = dead_pid - 1
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == live_pid)
    keep = [
        _mk(temp / "repo" / "pytest" / f"{os.getpid()}-a1b2c3"),
        _mk(temp / "repo" / "pytest" / f"{live_pid}-a1b2c3"),
        _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3", files=(PYTEST_KEPT_MARKER,)),
        _mk(temp / "repo" / "pytest" / "abc-a1b2c3"),
        _mk(temp / FLEET_DIRNAME / "pytest" / f"{dead_pid}-a1b2c3"),
    ]
    assert sweep.tombstone_dead_runs() == 0
    assert all(p.exists() for p in keep)


def test_tombstone_takes_a_kept_dir_only_past_the_kept_age(temp, dead_pid) -> None:
    run = _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3", files=(PYTEST_KEPT_MARKER,))
    marker = run / PYTEST_KEPT_MARKER
    now = time.time()
    os.utime(marker, (now - 6 * 86400, now - 6 * 86400))
    assert sweep.tombstone_dead_runs(now=now) == 0
    os.utime(marker, (now - 8 * 86400, now - 8 * 86400))
    assert sweep.tombstone_dead_runs(now=now) == 1
    assert not run.exists()


def test_tombstone_stops_when_check_latches(temp, dead_pid) -> None:
    for suffix in ("a1b2c3", "d4e5f6", "0a0b0c"):
        _mk(temp / "repo" / "pytest" / f"{dead_pid}-{suffix}")
    assert sweep.tombstone_dead_runs(check=lambda: True) == 1


def test_tombstone_checks_the_budget_on_a_live_run_too_and_stops_scanning(
    temp, dead_pid, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_pid = dead_pid - 1
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == live_pid)
    for suffix in ("a1b2c3", "d4e5f6", "0a0b0c"):
        _mk(temp / "repo" / "pytest" / f"{live_pid}-{suffix}")
    dead = _mk(temp / "repo" / "pytest" / f"{dead_pid}-ffffff")
    calls = 0

    def latch() -> bool:
        nonlocal calls
        calls += 1
        return True

    assert sweep.tombstone_dead_runs(check=latch) == 0
    assert calls == 1 and dead.exists()
    assert sweep.tombstone_dead_runs() == 1 and not dead.exists()


def test_tombstone_ignores_the_reap_dir_itself(temp, dead_pid) -> None:
    _mk(temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3")
    assert sweep.tombstone_dead_runs() == 0


def test_drain_removes_whole_trees(temp, dead_pid) -> None:
    tomb = _tree(_mk(temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3"))
    assert sweep.drain_tombstones(check=lambda: False) == 1 + 3 * 4 + 3 + 1
    assert not tomb.exists()


def test_drain_stops_at_check_and_resumes(temp, dead_pid) -> None:
    tomb = _tree(_mk(temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3"))
    total = sum(1 for _ in tomb.rglob("*")) + 1
    calls = 0

    def latch() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 5

    first = sweep.drain_tombstones(check=latch)
    assert first == 5 and tomb.exists()
    assert sweep.drain_tombstones(check=lambda: False) == total - first
    assert not tomb.exists()


def test_drain_never_follows_a_link_out_of_the_tree(temp, dead_pid, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("x")
    tomb = _mk(temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3")
    try:
        os.symlink(outside, tomb / "lnk", target_is_directory=True)
    except OSError:
        pytest.skip("symlink not permitted")
    sweep.drain_tombstones(check=lambda: False)
    assert (outside / "keep.txt").exists() and not tomb.exists()


def test_drain_skips_run_dirs_that_are_not_tombstoned(temp, dead_pid) -> None:
    run = _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3")
    assert sweep.drain_tombstones(check=lambda: False) == 0
    assert run.exists()


def test_sweep_reaps_a_dead_run_under_a_disk_fallback_root(
    temp, registry, dead_pid, keep_no_partials, monkeypatch
) -> None:
    disk = temp.parent / "vartmp" / "coordinator"
    monkeypatch.setattr(sweep, "pytest_sweep_roots", lambda: [temp.parent / "gone", disk])
    run = _mk(disk / "repo" / "pytest" / f"{dead_pid}-a1b2c3")
    sweep.sweep_dead_runs(registry_dir=registry)
    assert not run.exists()


def test_sweep_covers_the_throwaway_folder_and_keeps_a_live_run(
    temp, registry, dead_pid, keep_no_partials, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = temp.parent / "scratch" / "throwaway.noindex"
    monkeypatch.setattr(temp_layout, "_registered_throwaway_root", lambda: shared)
    monkeypatch.setattr(sweep, "pytest_sweep_roots", lambda: temp_layout.pytest_sweep_roots()[-1:])
    live_pid = dead_pid - 1
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == live_pid)
    live = _mk(shared / "repo" / "pytest" / f"{live_pid}-a1b2c3")
    dead = _mk(shared / "repo" / "pytest" / f"{dead_pid}-a1b2c3")
    clone = _mk(shared / "repo" / f"g-{dead_pid}-a1b2c3")
    sweep.sweep_dead_runs(registry_dir=registry)
    assert not dead.exists()
    assert live.exists() and clone.exists()


def test_tombstone_renames_without_a_walk(temp, dead_pid, monkeypatch) -> None:
    import shutil

    run = _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3")
    monkeypatch.setattr(os, "walk", lambda *a, **k: (_ for _ in ()).throw(AssertionError("walk")))
    monkeypatch.setattr(shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(AssertionError("rmtree")))
    try:
        assert sweep.tombstone_dead_runs(roots=[temp]) == 1
        assert not run.exists()
        assert (temp / "repo" / "pytest" / ".reap" / run.name).is_dir()
    finally:
        monkeypatch.undo()


def test_expired_kept_marker_is_tombstoned_fresh_one_is_not(temp, dead_pid) -> None:
    from coordinator_core.temp_layout import PYTEST_KEPT_MARKER, _KEPT_MAX_AGE_S

    fresh = _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3", files=(PYTEST_KEPT_MARKER,))
    stale = _mk(temp / "repo" / "pytest" / f"{dead_pid}-d4e5f6", files=(PYTEST_KEPT_MARKER,))
    old = time.time() - _KEPT_MAX_AGE_S - 10
    os.utime(stale / PYTEST_KEPT_MARKER, (old, old))
    assert sweep.tombstone_dead_runs(roots=[temp]) == 1
    assert fresh.exists()
    assert not stale.exists()
    assert (temp / "repo" / "pytest" / ".reap" / stale.name).is_dir()


def test_drain_stops_at_check_and_resumes(temp) -> None:
    reap = temp / "repo" / "pytest" / ".reap" / "9-abc123"
    reap.mkdir(parents=True)
    for name in ("a.txt", "b.txt", "c.txt"):
        (reap / name).write_text("x")
    names = ("a.txt", "b.txt", "c.txt")

    def check() -> bool:
        return sum((reap / name).exists() for name in names) < len(names)

    first = sweep.drain_tombstones(roots=[temp], check=check)
    assert first >= 1
    left = list(reap.rglob("*")) if reap.exists() else []
    assert left
    rest = sweep.drain_tombstones(roots=[temp], check=lambda: False)
    assert rest >= 1
    assert not reap.exists()


def test_drain_floor_deletes_past_a_spent_budget_then_stops(temp, dead_pid) -> None:
    tomb = _tree(_mk(temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3"))
    assert sweep.drain_tombstones(roots=[temp], check=lambda: True, min_entries=5) == 5
    assert tomb.exists()
    assert sweep.drain_tombstones(roots=[temp], check=lambda: True) == 0


def test_drain_floor_spans_pytest_dirs(temp, dead_pid) -> None:
    for repo in ("a", "b"):
        _mk(temp / repo / "pytest" / ".reap" / f"{dead_pid}-a1b2c3")
    assert sweep.drain_tombstones(roots=[temp], check=lambda: True, min_entries=3) == 3


def test_tombstone_counts_the_entries_the_drain_will_remove(temp, dead_pid) -> None:
    _tree(_mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3"))
    moved = sweep.tombstone_dead_runs(roots=[temp])
    assert moved == 1
    drained = sweep.drain_tombstones(roots=[temp], check=lambda: False)
    assert moved.entries == drained


def test_tombstone_entry_count_stops_at_the_budget_and_the_floor_never_touches_live_runs(
    temp, dead_pid, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_pid = dead_pid - 1
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == live_pid)
    live = _tree(_mk(temp / "repo" / "pytest" / f"{live_pid}-a1b2c3"))
    _tree(_mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3"))
    calls = 0

    def latch() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 4

    moved = sweep.tombstone_dead_runs(roots=[temp], check=latch)
    assert moved == 1 and moved.entries < 20
    sweep.drain_tombstones(roots=[temp], check=lambda: True, min_entries=moved.entries)
    assert all(p.exists() for p in live.rglob("*"))


def _reap_with_bytes(temp: Path, dead_pid: int, size: int) -> Path:
    run = temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3"
    run.mkdir(parents=True)
    (run / "big.bin").write_bytes(b"x" * size)
    return run


def test_reap_backlog_sums_sizes_and_flags_over_the_bar(temp, dead_pid) -> None:
    _reap_with_bytes(temp, dead_pid, 1000)
    under = sweep.reap_backlog(roots=[temp], bar_bytes=5000)
    assert under == {"bytes": 1000, "bar_bytes": 5000, "over": False, "complete": True}
    over = sweep.reap_backlog(roots=[temp], bar_bytes=500)
    assert over["over"] is True and over["bytes"] >= 1000


def test_reap_backlog_total_ignores_directory_sizes(temp, dead_pid, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _reap_with_bytes(temp, dead_pid, 1000)
    (run / "a" / "b").mkdir(parents=True)
    (run / "a" / "b" / "f.bin").write_bytes(b"x" * 234)
    real_scandir = os.scandir

    class _Entry:
        def __init__(self, entry) -> None:
            self._e = entry
            self.path = entry.path

        def is_dir(self, **kw):
            return self._e.is_dir(**kw)

        def is_file(self, **kw):
            return self._e.is_file(**kw)

        def stat(self, **kw):
            st = self._e.stat(**kw)
            if self._e.is_dir(follow_symlinks=False):
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 96, 0, 0, 0))
            return st

    class _Scan:
        def __init__(self, path) -> None:
            self._cm = real_scandir(path)

        def __enter__(self):
            return (_Entry(e) for e in self._cm.__enter__())

        def __exit__(self, *a):
            return self._cm.__exit__(*a)

    with monkeypatch.context() as m:
        m.setattr(sweep.os, "scandir", _Scan)
        report = sweep.reap_backlog(roots=[temp], bar_bytes=10 ** 6)
    assert report["bytes"] == 1234 and report["complete"] is True


def test_reap_backlog_partial_sum_already_over_reports_over_incomplete(temp, dead_pid) -> None:
    run = _reap_with_bytes(temp, dead_pid, 1000)
    for i in range(5):
        (run / f"d{i}").mkdir()
        (run / f"d{i}" / "f.bin").write_bytes(b"x" * 1000)
    report = sweep.reap_backlog(roots=[temp], bar_bytes=100)
    assert report["over"] is True and report["complete"] is False


def test_reap_backlog_budget_stop_is_incomplete_and_not_over(temp, dead_pid) -> None:
    _reap_with_bytes(temp, dead_pid, 1000)
    report = sweep.reap_backlog(roots=[temp], check=lambda: True, bar_bytes=5000)
    assert report == {"bytes": 0, "bar_bytes": 5000, "over": False, "complete": False}


def test_backlog_bar_reads_the_machine_local_key_and_defaults_to_five_gib(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MACHINE_LOCAL_PYTEST_REAP_BACKLOG_BAR_GIB", raising=False)
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, **_k: None)
    assert sweep.backlog_bar_bytes() == 5 * 1024 ** 3
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, **_k: "0.5" if key == sweep.KEY_BACKLOG_BAR_GIB else None)
    assert sweep.backlog_bar_bytes() == 512 * 1024 ** 2
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, **_k: "nonsense")
    assert sweep.backlog_bar_bytes() == 5 * 1024 ** 3


def test_backlog_cli_exits_one_only_when_over_the_bar(
    temp, dead_pid, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _reap_with_bytes(temp, dead_pid, 1000)
    monkeypatch.setattr(sweep, "backlog_bar_bytes", lambda: 5000)
    assert sweep.main(["--backlog"]) == 0
    assert json.loads(capsys.readouterr().out) == {"bytes": 1000, "bar_bytes": 5000, "over": False}
    monkeypatch.setattr(sweep, "backlog_bar_bytes", lambda: 500)
    assert sweep.main(["--backlog"]) == 1
    assert json.loads(capsys.readouterr().out)["over"] is True


def test_pytest_backlog_ignores_a_reap_unchanged_since_the_stamp(temp, dead_pid) -> None:
    run = _reap_with_bytes(temp, dead_pid, 10)
    reap = run.parent
    assert sweep.pytest_backlog(roots=[temp])
    future = time.time() + 100
    assert not sweep.pytest_backlog(roots=[temp], since=future)
    assert sweep.pytest_backlog(roots=[temp], since=reap.stat().st_mtime - 1)


def _mk_tiered(pytest_dir: Path, pid: int, tier: str | None, n: int, age: float) -> Path:
    run = _mk(pytest_dir / f"{pid}-{n:06x}")
    if tier is not None:
        (run / sweep.SUITE_TIER_MARKER).write_text(tier)
    when = time.time() - age
    os.utime(run, (when, when))
    return run


def test_retention_keeps_two_per_suite_tier_and_ten_partials(temp, registry, dead_pid, monkeypatch) -> None:
    live_pid = dead_pid - 1
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == live_pid)
    pdir = temp / "repo" / "pytest"
    fast = [_mk_tiered(pdir, dead_pid, "fast", i, 100 + i) for i in range(4)]
    full = [_mk_tiered(pdir, dead_pid, "full", 0x10 + i, 100 + i) for i in range(4)]
    part = [_mk_tiered(pdir, dead_pid, None, 0x20 + i, 100 + i) for i in range(13)]
    live = [_mk_tiered(pdir, live_pid, "fast", 0x40 + i, 5000 + i) for i in range(3)]
    recs = sweep.sweep_dead_runs(registry_dir=registry)
    assert [p.exists() for p in fast] == [True, True, False, False]
    assert [p.exists() for p in full] == [True, True, False, False]
    assert [p.exists() for p in part] == [True] * 10 + [False] * 3
    assert all(p.exists() for p in live)
    assert len(recs) == 2 + 2 + 3 and {r["action"] for r in recs} == {"deleted"}


def test_retention_tiers_do_not_share_a_budget(temp, dead_pid) -> None:
    pdir = temp / "repo" / "pytest"
    fast = [_mk_tiered(pdir, dead_pid, "fast", i, 10 + i) for i in range(2)]
    part = [_mk_tiered(pdir, dead_pid, None, 0x20 + i, 1 + i) for i in range(12)]
    assert sweep.retain_recent(pdir, time.time()) == part[10:]
    assert all(p.exists() is False for p in part[10:]) and all(p.exists() for p in fast)


def test_retention_counts_per_repo_and_dry_run_moves_nothing(temp, dead_pid) -> None:
    a = [_mk_tiered(temp / "a" / "pytest", dead_pid, None, i, 10 + i) for i in range(12)]
    b = [_mk_tiered(temp / "b" / "pytest", dead_pid, None, i, 10 + i) for i in range(3)]
    assert sweep.retain_recent(temp / "a" / "pytest", apply=False) == a[10:]
    assert all(p.exists() for p in a)
    assert sweep.retain_recent(temp / "b" / "pytest") == []
    assert all(p.exists() for p in b)


def test_retention_never_counts_or_moves_kept_link_or_own(temp, dead_pid) -> None:
    pdir = temp / "repo" / "pytest"
    kept = _mk_tiered(pdir, dead_pid, "fast", 1, 1)
    (kept / PYTEST_KEPT_MARKER).write_text("")
    own = _mk_tiered(pdir, os.getpid(), "fast", 2, 2)
    old = [_mk_tiered(pdir, dead_pid, "fast", 0x10 + i, 100 + i) for i in range(2)]
    assert sweep.retain_recent(pdir, time.time()) == []
    assert kept.exists() and own.exists() and all(p.exists() for p in old)


def test_unreadable_or_unknown_tier_marker_counts_as_partial(temp, dead_pid) -> None:
    run = _mk_tiered(temp / "repo" / "pytest", dead_pid, "bogus", 1, 1)
    assert sweep.run_tier(run) == "partial"


def test_partial_keep_reads_the_machine_local_key(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.machine_resolver as mr

    monkeypatch.setattr(mr, "registry_get", lambda key: "3" if key == sweep.KEY_PARTIAL_KEEP else None)
    assert sweep.partial_keep() == 3
    monkeypatch.setattr(mr, "registry_get", lambda key: None)
    assert sweep.partial_keep() == 10
    monkeypatch.setattr(mr, "registry_get", lambda key: "junk")
    assert sweep.partial_keep() == 10


def test_tombstone_with_retain_moves_only_runs_beyond_retention(temp, dead_pid) -> None:
    pdir = temp / "repo" / "pytest"
    fast = [_mk_tiered(pdir, dead_pid, "fast", i, 100 + i) for i in range(4)]
    part = [_mk_tiered(pdir, dead_pid, None, 0x20 + i, 100 + i) for i in range(12)]
    moved = sweep.tombstone_dead_runs(roots=[temp], retain=True)
    assert int(moved) == 2 + 2
    assert [p.exists() for p in fast] == [True, True, False, False]
    assert [p.exists() for p in part] == [True] * 10 + [False] * 2
    assert int(sweep.tombstone_dead_runs(roots=[temp])) == 12


def test_backlog_with_retain_ignores_runs_inside_retention(temp, dead_pid) -> None:
    pdir = temp / "repo" / "pytest"
    _mk_tiered(pdir, dead_pid, "fast", 1, 10)
    assert sweep.pytest_backlog(roots=[temp])
    assert not sweep.pytest_backlog(roots=[temp], retain=True)


def test_write_tier_marker_makes_run_tier_classify_it(temp, dead_pid) -> None:
    run = _mk(temp / "repo" / "pytest" / f"{dead_pid}-000001")
    assert sweep.run_tier(run) == "partial"
    assert sweep.write_tier_marker(run, "full") and sweep.run_tier(run) == "full"
    assert not sweep.write_tier_marker(run, "bogus") and sweep.run_tier(run) == "full"



def test_plugin_stamps_the_exported_suite_tier_on_a_run_dir_and_only_there(tmp_path, monkeypatch) -> None:
    from coordinator_core.testing import fs_containment as fc

    run = tmp_path / "4242-abcdef"
    other = tmp_path / "scratch"
    run.mkdir()
    other.mkdir()
    monkeypatch.setenv(sweep.SUITE_TIER_ENV, "fast")
    fc._mark_suite_tier(run)
    fc._mark_suite_tier(other)
    assert sweep.run_tier(run) == "fast"
    assert not (other / sweep.SUITE_TIER_MARKER).exists()
    monkeypatch.delenv(sweep.SUITE_TIER_ENV)
    unmarked = tmp_path / "4243-abcdef"
    unmarked.mkdir()
    fc._mark_suite_tier(unmarked)
    assert sweep.run_tier(unmarked) == "partial"
    monkeypatch.setenv(sweep.SUITE_TIER_ENV, "bogus")
    fc._mark_suite_tier(unmarked)
    assert sweep.run_tier(unmarked) == "partial"


def test_suite_runners_export_the_tier_during_the_run_and_restore_it(monkeypatch) -> None:
    from coordinator_core.testing import full_runner

    monkeypatch.delenv(sweep.SUITE_TIER_ENV, raising=False)
    with full_runner._exported_tier("full"):
        assert os.environ[sweep.SUITE_TIER_ENV] == "full"
    assert sweep.SUITE_TIER_ENV not in os.environ
    monkeypatch.setenv(sweep.SUITE_TIER_ENV, "fast")
    with full_runner._exported_tier("full"):
        assert os.environ[sweep.SUITE_TIER_ENV] == "full"
    assert os.environ[sweep.SUITE_TIER_ENV] == "fast"


def test_drain_stops_at_the_entry_cap_and_reports_counts_bytes_and_reason(temp, dead_pid) -> None:
    tomb = _tree(_mk(temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3"))
    report = sweep.drain_tombstones(roots=[temp], max_entries=5)
    assert report == 5 and report.stop_reason == sweep.STOP_ENTRY_CAP
    assert report.bytes_freed >= 1 and report.failed == 0
    assert tomb.exists()
    rest = sweep.drain_tombstones(roots=[temp])
    assert rest.stop_reason == sweep.STOP_DONE and not tomb.exists()
    assert rest.bytes_freed + report.bytes_freed >= 13


def test_drain_stops_at_the_time_budget_with_progress(temp, dead_pid, monkeypatch: pytest.MonkeyPatch) -> None:
    tomb = _tree(_mk(temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3"))
    ticks = iter(range(10_000))
    monkeypatch.setattr(sweep.time, "monotonic", lambda: float(next(ticks)))
    report = sweep.drain_tombstones(roots=[temp], budget_seconds=6.5)
    assert 0 < report < 1 + 3 * 4 + 3 and report.stop_reason == sweep.STOP_BUDGET
    assert tomb.exists()


def test_drain_with_a_spent_budget_and_nothing_freed_says_no_progress(temp, dead_pid) -> None:
    tomb = _tree(_mk(temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3"))
    report = sweep.drain_tombstones(roots=[temp], budget_seconds=0)
    assert report == 0 and report.bytes_freed == 0 and report.stop_reason == sweep.STOP_NO_PROGRESS
    assert tomb.exists()


def test_drain_of_unremovable_entries_stops_within_budget_saying_why(
    temp, dead_pid, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tree(_mk(temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3"))

    def locked(*_a, **_k):
        raise PermissionError("locked")

    with monkeypatch.context() as m:  # trap: teardown's warm-base rmtree needs the real unlink/rmdir back
        m.setattr(os, "unlink", locked)
        m.setattr(os, "rmdir", locked)
        report = sweep.drain_tombstones(roots=[temp], fail_limit=4)
    assert report == 0 and report.bytes_freed == 0
    assert report.stop_reason == sweep.STOP_NO_PROGRESS and report.failed == 4


def test_drain_floor_does_not_lift_the_entry_cap(temp, dead_pid) -> None:
    _tree(_mk(temp / "repo" / "pytest" / ".reap" / f"{dead_pid}-a1b2c3"))
    report = sweep.drain_tombstones(roots=[temp], check=lambda: True, min_entries=10, max_entries=3)
    assert report == 3 and report.stop_reason == sweep.STOP_ENTRY_CAP


def test_drain_defaults_are_finite() -> None:
    import inspect

    params = inspect.signature(sweep.drain_tombstones).parameters
    assert params["budget_seconds"].default is not None and params["budget_seconds"].default > 0
    assert params["max_entries"].default is not None
    assert params["fail_limit"].default is not None


def test_main_prints_the_drain_report(temp, dead_pid, keep_no_partials, capsys: pytest.CaptureFixture[str]) -> None:
    _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3")
    assert sweep.main([]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    drain = lines[-1]["drain"]
    assert drain["entries_removed"] >= 1 and drain["stop_reason"] == sweep.STOP_DONE
    assert {"bytes_freed", "failed", "elapsed_s"} <= set(drain)


def _settings_rows() -> list:
    path = deletion_log.log_path(None)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_bytes().splitlines() if line]


def test_a_drained_run_has_its_row_before_the_first_removal(
    temp, tmp_path, dead_pid, keep_no_partials, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3")
    seen = []
    real = os.unlink

    def unlink(path, *a, **k):
        if os.path.basename(os.fspath(path)) == "a.txt":
            seen.append(_settings_rows())
        real(path, *a, **k)

    monkeypatch.setattr(os, "unlink", unlink)
    sweep.sweep_dead_runs()
    (row,) = seen[0]
    assert (row["deleter"], row["bytes"]) == ("pytest_basetemp_sweep", None)
    assert os.path.basename(os.path.dirname(row["path"])) == sweep.REAP_DIRNAME


def test_a_dry_run_writes_no_row(
    temp, tmp_path, dead_pid, keep_no_partials, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    run = _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3")
    sweep.sweep_dead_runs(apply=False)
    assert run.exists() and not deletion_log.log_path(None).exists()


def test_an_unwritable_log_does_not_stop_the_drain(
    temp, tmp_path, dead_pid, keep_no_partials, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "home").write_text("")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    run = _mk(temp / "repo" / "pytest" / f"{dead_pid}-a1b2c3")
    (record,) = sweep.sweep_dead_runs()
    assert record["action"] == "deleted" and not run.exists()
    assert list((temp / "repo" / "pytest" / sweep.REAP_DIRNAME).iterdir()) == []
