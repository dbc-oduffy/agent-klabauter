"""Every sweep that can remove a TMPDIR child keeps a candidate holding a pymp-* dir a live process listens in."""
from __future__ import annotations

import getpass
import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from coordinator_core.ops.scratchpad_sweep import sweep_scratchpads
from coordinator_core.warm import pytest_basetemp_sweep as sw

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not os.path.exists("/proc/net/unix"),
    reason="liveness comes from /proc/net/unix",
)

NOW = 1_000_000_000.0
DAY = 86400.0
SID = "33333333-3333-3333-3333-333333333333"
SLUG = "X--demo-repo"
REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def root():
    """A short root: AF_UNIX paths top out near 108 bytes, which pytest's tmp_path can exceed."""
    path = Path(tempfile.mkdtemp(prefix="p", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


class _Forkserver:
    """A listening unix socket at ``<holder>/pymp-abc/sock-1``, the shape the multiprocessing forkserver binds."""

    def __init__(self, holder: Path) -> None:
        self.dir = holder / "pymp-abc"
        self.dir.mkdir(parents=True)
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(str(self.dir / "sock-1"))
        self.sock.listen(1)

    def stop(self) -> None:
        self.sock.close()


@pytest.fixture
def forkserver_factory():
    made = []

    def make(holder: Path) -> _Forkserver:
        fs = _Forkserver(holder)
        made.append(fs)
        return fs

    yield make
    for fs in made:
        fs.stop()


def _age(path: Path, secs: float, *, base: float | None = None) -> None:
    stamp = (time.time() if base is None else base) - secs
    os.utime(path, (stamp, stamp))


def _age_tree(path: Path, secs: float) -> None:
    for sub in [*path.rglob("*"), path]:
        _age(sub, secs)


def _scratch_sweep(root: Path, **kw):
    return sweep_scratchpads(
        temp_root=str(root),
        slug_to_root_map={SLUG: "C:/demo-repo"},
        self_session_id="44444444-4444-4444-4444-444444444444",
        reclaim=True,
        **kw,
    )


@pytest.fixture(autouse=True)
def _dead_sessions(monkeypatch):
    monkeypatch.setattr("coordinator_core.ops.scratchpad_sweep._session_liveness.session_live", lambda *a, **k: False)


def _scratchpad(root: Path) -> Path:
    scratch = root / "claude" / SLUG / SID / "scratchpad"
    scratch.mkdir(parents=True)
    (scratch / "a.txt").write_text("x")
    return scratch


def test_scratchpad_sweep_keeps_a_scratchpad_holding_a_live_pymp_dir(root, forkserver_factory):
    scratch = _scratchpad(root)
    fs = forkserver_factory(scratch)
    _age_tree(scratch, 10 * DAY)
    result = _scratch_sweep(root)
    assert fs.dir.is_dir() and scratch.is_dir()
    assert result["entries"][0]["verdict"] == "kept-live-pymp"


def test_scratchpad_sweep_still_reclaims_once_the_pymp_dir_is_dead(root, forkserver_factory):
    scratch = _scratchpad(root)
    forkserver_factory(scratch).stop()
    _age_tree(scratch, 10 * DAY)
    result = _scratch_sweep(root)
    assert not scratch.exists()
    assert result["entries"][0]["verdict"] == "reclaimed"


def test_scratchpad_size_cut_keeps_a_live_pymp_dir_too(root, forkserver_factory):
    scratch = _scratchpad(root)
    fs = forkserver_factory(scratch)
    _age_tree(scratch, 0.1 * DAY)
    result = _scratch_sweep(root, size_cut_target_bytes=0, size_cut_floor_days=0)
    assert fs.dir.is_dir()
    assert result["entries"][0]["verdict"] == "kept-live-pymp"


def test_basetemp_sweep_keeps_a_basetemp_holding_a_live_pymp_dir(root, forkserver_factory):
    basetemp = root / f"pytest-of-{getpass.getuser()}" / "pytest-1"
    basetemp.mkdir(parents=True)
    fs = forkserver_factory(basetemp)
    for path in (basetemp / "pymp-abc", basetemp):
        _age(path, 7 * 3600, base=NOW)
    report = sw.sweep_once(temp_root=str(root), now=NOW, keep_newest=0, pid_alive=lambda pid: False, sleep=lambda s: None)
    assert fs.dir.is_dir()
    assert report["removed"] == [] and report["kept_live_pymp"] == ["pytest-1"]


def test_a_live_pymp_dir_nested_below_the_candidate_keeps_it(root, forkserver_factory):
    candidate = root / "cand"
    forkserver_factory(candidate / "run" / "tmp")
    assert sw.holds_live_pymp(candidate, sw.live_pymp_dirs())


def test_basetemp_sweep_still_removes_a_dead_pymp_basetemp(root, forkserver_factory):
    basetemp = root / f"pytest-of-{getpass.getuser()}" / "pytest-1"
    basetemp.mkdir(parents=True)
    forkserver_factory(basetemp).stop()
    for path in (basetemp / "pymp-abc", basetemp):
        _age(path, 7 * 3600, base=NOW)
    report = sw.sweep_once(temp_root=str(root), now=NOW, keep_newest=0, pid_alive=lambda pid: False, sleep=lambda s: None)
    assert report["removed"] == ["pytest-1"] and not basetemp.exists()


def test_coordinator_root_sweep_keeps_an_aged_entry_holding_a_live_pymp_dir(root, forkserver_factory):
    entry = root / "coordinator" / "_fleet" / "workflow-stopped-abc"
    entry.mkdir(parents=True)
    fs = forkserver_factory(entry)
    os.utime(entry, (NOW - 8 * DAY, NOW - 8 * DAY))
    report = sw.sweep_coordinator_roots(
        temp_root=str(root), now=NOW, pid_alive=lambda pid: False, sleep=lambda s: None, size_budget_bytes=None
    )
    assert fs.dir.is_dir()
    assert report["removed"] == [] and report["kept_live_pymp"] == [str(entry)]


def test_coordinator_root_sweep_keeps_a_dead_owner_run_temp_dir_holding_a_live_pymp_dir(root, forkserver_factory):
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    run_temp = root / "coordinator" / "repo-abc" / "run-temp"
    live_run = run_temp / f"{proc.pid}-abcdef-x"
    dead_run = run_temp / f"{proc.pid}-fedcba-x"
    live_run.mkdir(parents=True)
    dead_run.mkdir()
    fs = forkserver_factory(live_run)
    sw.sweep_coordinator_roots(temp_root=str(root), sleep=lambda s: None, size_budget_bytes=None)
    assert fs.dir.is_dir() and not dead_run.exists()


def _litter_module():
    spec = importlib.util.spec_from_file_location("litter_sweep", REPO_ROOT / "coordinator/bin/warm-runtime-litter-sweep.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_litter_sweep_keeps_a_clone_dir_holding_a_live_pymp_dir(root, forkserver_factory, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT / "coordinator/bin"))
    litter = _litter_module()
    base = root / "warm"
    live_entry = base / "aaaa"
    dead_entry = base / "bbbb"
    live_entry.mkdir(parents=True)
    dead_entry.mkdir()
    fs = forkserver_factory(live_entry)
    removed, kept_live, _, failures = litter._sweep(base, apply=True)
    assert fs.dir.is_dir() and not dead_entry.exists()
    assert (removed, kept_live, failures) == (1, 1, [])
