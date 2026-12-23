"""forkserver_health: dead detect, reset, path-naming error and pymp liveness, on a real forkserver."""
from __future__ import annotations

import errno
import multiprocessing
import os
import shutil
import signal
import socket
import sys
import tempfile
import time
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import forkserver as mp_forkserver
from multiprocessing import process as mp_process

import pytest

from coordinator_core.warm import forkserver_health as fh

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or "forkserver" not in multiprocessing.get_all_start_methods(),
    reason="forkserver start method is POSIX only",
)

_LINUX_SOCKET_LISTING = pytest.mark.skipif(
    not os.path.exists("/proc/net/unix"), reason="needs /proc/net/unix"
)


def _spawn_one() -> int:
    ctx = multiprocessing.get_context("forkserver")
    with ProcessPoolExecutor(max_workers=1, mp_context=ctx) as pool:
        return pool.submit(os.getpid).result(timeout=60)


@pytest.fixture
def fresh_forkserver(monkeypatch):
    """A forkserver bound under a short private TMPDIR, torn down with no leaked pymp dir."""
    fh.reset_forkserver()
    base = tempfile.mkdtemp(prefix="fsh-", dir="/tmp")
    monkeypatch.setattr(tempfile, "tempdir", base)
    config = mp_process.current_process()._config
    saved = config.pop("tempdir", None)
    try:
        yield base
    finally:
        fh.reset_forkserver()
        leftover = config.pop("tempdir", None)
        if leftover:
            fh._cancel_tempdir_finalizer(leftover)
            shutil.rmtree(leftover, ignore_errors=True)
        if saved is not None:
            config["tempdir"] = saved
        shutil.rmtree(base, ignore_errors=True)


def _start_forkserver() -> str:
    _spawn_one()
    path = fh.forkserver_socket_path()
    assert path is not None
    return path


def test_not_started_is_not_dead():
    fh.reset_forkserver()
    assert fh.forkserver_socket_path() is None
    assert fh.forkserver_dead() is False


def test_running_forkserver_is_not_dead(fresh_forkserver):
    path = _start_forkserver()
    assert os.path.exists(path)
    assert fh.forkserver_dead() is False


def test_removed_socket_dir_is_dead_and_reset_recovers(fresh_forkserver):
    old = _start_forkserver()
    old_dir = os.path.dirname(old)
    shutil.rmtree(old_dir)
    assert fh.forkserver_dead() is True

    fh.reset_forkserver()
    assert fh.forkserver_socket_path() is None
    assert fh.forkserver_dead() is False

    assert _spawn_one() > 0
    new = fh.forkserver_socket_path()
    assert new is not None and os.path.exists(new)
    assert os.path.dirname(new) != old_dir


def test_stdlib_stop_raises_on_missing_dir_but_reset_does_not(fresh_forkserver):
    old = _start_forkserver()
    shutil.rmtree(os.path.dirname(old))
    with pytest.raises(FileNotFoundError):
        mp_forkserver._forkserver._stop()
    mp_forkserver._forkserver._forkserver_address = old
    mp_forkserver._forkserver._forkserver_authkey = b"x"
    fh.reset_forkserver()
    assert mp_forkserver._forkserver._forkserver_address is None
    assert mp_forkserver._forkserver._forkserver_authkey is None


def test_dead_forkserver_process_is_dead_and_reset_recovers(fresh_forkserver):
    _start_forkserver()
    pid = mp_forkserver._forkserver._forkserver_pid
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    assert fh.forkserver_dead() is True

    fh.reset_forkserver()
    assert _spawn_one() > 0
    assert fh.forkserver_dead() is False


def test_killed_unreaped_forkserver_is_dead_and_reset_recovers(fresh_forkserver):
    _start_forkserver()
    pid = mp_forkserver._forkserver._forkserver_pid
    os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 10
    while not fh.forkserver_dead() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert fh.forkserver_dead() is True

    fh.reset_forkserver()
    assert _spawn_one() > 0
    assert fh.forkserver_dead() is False


def test_socket_missing_error_names_the_path():
    path = "/tmp/pymp-zzzzzzzz/sock-yyyyyyyy"
    err = fh.ForkserverSocketMissing(path)
    assert isinstance(err, FileNotFoundError)
    assert err.errno == errno.ENOENT
    assert err.filename == path
    assert path in str(err)


@_LINUX_SOCKET_LISTING
def test_live_forkserver_dir_is_live(fresh_forkserver):
    path = _start_forkserver()
    assert fh.pymp_dir_is_live(os.path.dirname(path)) is True


@_LINUX_SOCKET_LISTING
def test_stale_dir_with_dead_socket_file_is_not_live(fresh_forkserver):
    stale = os.path.join(fresh_forkserver, "pymp-stale000")
    os.mkdir(stale)
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(os.path.join(stale, "sock-dead0000"))
    sock.listen()
    assert fh.pymp_dir_is_live(stale) is True
    sock.close()
    assert os.path.exists(os.path.join(stale, "sock-dead0000"))
    assert fh.pymp_dir_is_live(stale) is False


@_LINUX_SOCKET_LISTING
def test_precomputed_listing_decides_without_rereading(fresh_forkserver, monkeypatch):
    path = _start_forkserver()
    live = fh.live_pymp_dirs()
    monkeypatch.setattr(fh, "_PROC_NET_UNIX", "/nonexistent/net/unix")
    assert fh.pymp_dir_is_live(os.path.dirname(path), live=live) is True
    assert fh.pymp_dir_is_live(os.path.join(fresh_forkserver, "pymp-nobody00"), live=live) is False


def test_undecidable_liveness_keeps_the_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "_PROC_NET_UNIX", str(tmp_path / "absent"))
    assert fh.live_pymp_dirs() is None
    assert fh.pymp_dir_is_live(tmp_path / "pymp-whatever") is True


def _load_probe():
    import importlib.util

    path = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "warm-forkserver-recovery-probe.py"
    spec = importlib.util.spec_from_file_location("_warm_forkserver_recovery_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_probe_breadcrumb_pids_keep_only_live_servers(tmp_path):
    import json

    probe = _load_probe()
    for name, pid in (("live", os.getpid()), ("gone", 2**22 + 12345)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "warm.json").write_text(json.dumps({"pid": pid}), encoding="utf-8")
    (tmp_path / "junk").mkdir()
    (tmp_path / "junk" / "warm.json").write_text("{not json", encoding="utf-8")
    assert probe._live_breadcrumb_pids(tmp_path) == [os.getpid()]
    assert probe._live_breadcrumb_pids(tmp_path / "absent") == []


@_LINUX_SOCKET_LISTING
def test_probe_finds_the_pymp_dir_a_process_listens_in():
    probe = _load_probe()
    tmp_path = Path(tempfile.mkdtemp(prefix="fh", dir="/tmp"))
    try:
        _probe_pymp_body(probe, tmp_path)
    finally:
        shutil.rmtree(tmp_path, ignore_errors=True)


def _probe_pymp_body(probe, tmp_path):
    pymp = tmp_path / "pymp-abc"
    pymp.mkdir()
    other = tmp_path / "plain"
    other.mkdir()
    with socket.socket(socket.AF_UNIX) as bound, socket.socket(socket.AF_UNIX) as unrelated:
        bound.bind(str(pymp / "sock-1"))
        bound.listen(1)
        unrelated.bind(str(other / "sock-2"))
        unrelated.listen(1)
        assert probe.pymp_dirs_listened_by(os.getpid()) == [str(pymp)]


def _count_reaps(monkeypatch) -> list:
    reaped: list = []
    monkeypatch.setattr(fh, "_reap", lambda pid: reaped.append(pid))
    return reaped


@pytest.fixture(params=["waitid", "no-waitid"])
def wait_call(request, monkeypatch):
    if request.param == "no-waitid":
        monkeypatch.delattr(os, "waitid", raising=False)
    elif not hasattr(os, "waitid"):
        pytest.skip("needs os.waitid")


def test_a_spawn_after_a_dead_check_starts_a_fresh_forkserver_without_a_reset(fresh_forkserver, wait_call):
    _start_forkserver()
    os.kill(mp_forkserver._forkserver._forkserver_pid, signal.SIGKILL)
    deadline = time.monotonic() + 10
    while not fh.forkserver_dead() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert fh.forkserver_dead() is True

    assert _spawn_one() > 0
    assert fh.forkserver_dead() is False


def test_a_forkserver_someone_else_collected_is_dead_and_reset_recovers(fresh_forkserver, wait_call):
    _start_forkserver()
    pid = mp_forkserver._forkserver._forkserver_pid
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    assert fh.forkserver_dead() is True

    fh.reset_forkserver()
    assert _spawn_one() > 0


def test_reset_still_reaps_a_live_forkserver_it_did_not_collect(fresh_forkserver, monkeypatch):
    _start_forkserver()
    pid = mp_forkserver._forkserver._forkserver_pid
    reaped = _count_reaps(monkeypatch)

    fh.reset_forkserver()
    deadline = time.monotonic() + 5
    while not reaped and time.monotonic() < deadline:
        time.sleep(0.02)
    assert reaped == [pid]
    try:
        os.waitpid(pid, 0)
    except OSError:
        pass
