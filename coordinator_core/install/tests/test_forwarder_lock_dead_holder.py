"""Falsifier: the install forwarder step acquires a dead-holder bin lock without waiting.

The dead-holder state is built for real, with no patched lock backend: a child
process takes ``held_lock(bin_dst)`` and exits without releasing, while a
surviving grandchild keeps the kernel lock (POSIX: the inherited fd; win32: the
grandchild takes the msvcrt lock itself once the child is gone). The sidecar's
metadata still names the exited child.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.install import substrate
from coordinator_core.locked_write import LockTimeout, _lock_key, held_lock

pytestmark = pytest.mark.complete

_REPO_ROOT = Path(__file__).resolve().parents[3]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_GRANDCHILD_POSIX = """
import sys, time
from pathlib import Path
Path(sys.argv[1]).write_text("ready")
stop = Path(sys.argv[2])
end = time.monotonic() + 300
while not stop.exists() and time.monotonic() < end:
    time.sleep(0.1)
"""

_GRANDCHILD_WIN32 = """
import ctypes, msvcrt, os, sys, time
from ctypes import wintypes
from pathlib import Path
lock_path, ready = sys.argv[1], sys.argv[2]
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateFileW.restype = wintypes.HANDLE
k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
h = k.CreateFileW(lock_path, 0xC0000000, 7, None, 3, 0x80, None)
fd = msvcrt.open_osfhandle(h, os.O_RDWR)
deadline = time.monotonic() + 60
while True:
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        break
    except OSError:
        if time.monotonic() > deadline:
            raise
        time.sleep(0.02)
Path(ready).write_text("ready")
stop = Path(sys.argv[3])
end = time.monotonic() + 300
while not stop.exists() and time.monotonic() < end:
    time.sleep(0.1)
"""

_CHILD = """
import json, os, subprocess, sys
from pathlib import Path
from coordinator_core.locked_write import held_lock
bin_dst, lock_dir, lock_path, ready, info, gc_script, stop = sys.argv[1:8]
flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
with held_lock(Path(bin_dst), lock_dir=Path(lock_dir), holder_label="forwarder-self-heal"):
    if sys.platform == "win32":
        gc = subprocess.Popen(
            [sys.executable, gc_script, lock_path, ready, stop],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    else:
        ino = os.stat(lock_path).st_ino
        fd = None
        for f in range(3, 256):
            try:
                if os.fstat(f).st_ino == ino:
                    fd = f
                    break
            except OSError:
                continue
        os.set_inheritable(fd, True)
        gc = subprocess.Popen(
            [sys.executable, gc_script, ready, stop],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=[fd], close_fds=True,
        )
    Path(info).write_text(json.dumps({"child": os.getpid(), "grandchild": gc.pid}))
    os._exit(0)
"""


@dataclass
class DeadHolder:
    bin_dst: Path
    lock_path: Path
    child_pid: int
    grandchild_pid: int


def _write_metadata(lock_path: Path, record: "dict[str, object]") -> None:
    """Overwrite the sidecar's holder record (offset 1, outside the msvcrt lock byte)."""
    fd = os.open(str(lock_path), os.O_RDWR)
    try:
        payload = json.dumps(record).encode("utf-8")
        os.lseek(fd, 1, os.SEEK_SET)
        os.write(fd, payload)
        os.ftruncate(fd, 1 + len(payload))
    finally:
        os.close(fd)


def _stop_grandchild(tmp_path: Path) -> None:
    """The grandchild is not in this process's tree, so it is told to exit through a stop file."""
    (tmp_path / "stop").write_text("stop")


def plant_dead_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DeadHolder:
    """Plant a bin sidecar whose kernel lock a live grandchild holds and whose record names an exited child."""
    lock_root = tmp_path / "lock-root"
    monkeypatch.setenv("COORDINATOR_LOCK_ROOT", str(lock_root))
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    lock_dir = lock_root / "coordinator-locks"
    lock_path = lock_dir / f"{_lock_key(bin_dst)}.lock"

    gc_script = tmp_path / "grandchild.py"
    gc_script.write_text(
        _GRANDCHILD_WIN32 if sys.platform == "win32" else _GRANDCHILD_POSIX, encoding="utf-8"
    )
    ready = tmp_path / "ready"
    info = tmp_path / "info.json"
    env = {**os.environ, "COORDINATOR_LOCK_ROOT": str(lock_root)}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_REPO_ROOT), env.get("PYTHONPATH", "")]))
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, str(bin_dst), str(lock_dir), str(lock_path),
         str(ready), str(info), str(gc_script), str(tmp_path / "stop")],
        env=env, cwd=str(_REPO_ROOT), capture_output=True, text=True, timeout=60,
        creationflags=_NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stderr
    pids = json.loads(info.read_text(encoding="utf-8"))
    holder = DeadHolder(bin_dst, lock_path, pids["child"], pids["grandchild"])

    deadline = time.monotonic() + 30
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not ready.exists():
        _stop_grandchild(tmp_path)
        pytest.fail("grandchild never took the kernel lock")
    while run_scratch.pid_alive(holder.child_pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not run_scratch.pid_alive(holder.child_pid)
    assert run_scratch.pid_alive(holder.grandchild_pid)
    return holder


@pytest.fixture
def dead_holder(tmp_path, monkeypatch):
    holder = plant_dead_holder(tmp_path, monkeypatch)
    try:
        yield holder
    finally:
        _stop_grandchild(tmp_path)


def _run_forwarder_step(holder: DeadHolder) -> float:
    started = time.monotonic()
    substrate._write_agent_helper_forwarders({"widget": "widget.py"}, holder.bin_dst, False)
    return time.monotonic() - started


def test_metadata_names_the_exited_child(dead_holder):
    fd = os.open(str(dead_holder.lock_path), os.O_RDONLY)
    try:
        os.lseek(fd, 1, os.SEEK_SET)
        record = json.loads(os.read(fd, 4096).decode("utf-8"))
    finally:
        os.close(fd)
    assert record["pid"] == dead_holder.child_pid
    assert record["holder"] == "forwarder-self-heal"


@pytest.mark.deliberate_wall_clock(reason="the holder is dead; the lock must be taken without a wait")
def test_forwarder_step_acquires_a_dead_pid_holder_without_waiting(dead_holder):
    inode_before = dead_holder.lock_path.stat().st_ino

    elapsed = _run_forwarder_step(dead_holder)

    assert elapsed < 1.0
    assert (dead_holder.bin_dst / "widget").is_file()
    if sys.platform == "win32":
        assert dead_holder.lock_path.stat().st_ino != inode_before


@pytest.mark.deliberate_wall_clock(reason="the holder is dead; the lock must be taken without a wait")
def test_forwarder_step_acquires_a_reused_pid_holder_without_waiting(dead_holder):
    _write_metadata(
        dead_holder.lock_path,
        {"pid": dead_holder.grandchild_pid, "holder": "forwarder-self-heal",
         "acquired_at": "2026-01-01T00:00:00+00:00", "procStart": "1"},
    )
    assert run_scratch.proc_start(dead_holder.grandchild_pid) != "1"
    inode_before = dead_holder.lock_path.stat().st_ino

    elapsed = _run_forwarder_step(dead_holder)

    assert elapsed < 1.0
    assert (dead_holder.bin_dst / "widget").is_file()
    if sys.platform == "win32":
        assert dead_holder.lock_path.stat().st_ino != inode_before


def test_live_holder_naming_itself_still_times_out(dead_holder):
    start = run_scratch.proc_start(dead_holder.grandchild_pid)
    assert start
    _write_metadata(
        dead_holder.lock_path,
        {"pid": dead_holder.grandchild_pid, "holder": "forwarder-self-heal",
         "acquired_at": "2026-01-01T00:00:00+00:00", "procStart": start},
    )

    with pytest.raises(LockTimeout):
        with held_lock(dead_holder.bin_dst, holder_label="install-substrate-forwarders", timeout=0.3):
            pytest.fail("a live self-naming holder must not be reclaimed")


def test_unavailable_guard_never_reclaims_a_dead_pid_holder(dead_holder, monkeypatch):
    from coordinator_core import locked_write

    monkeypatch.setattr(locked_write, "_guard_acquire", lambda meta_path, wait: (None, "unavailable"))
    inode_before = dead_holder.lock_path.stat().st_ino

    with pytest.raises(LockTimeout):
        with held_lock(dead_holder.bin_dst, holder_label="install-substrate-forwarders", timeout=0.3):
            pytest.fail("an unguarded caller must not reclaim a dead holder")

    assert dead_holder.lock_path.stat().st_ino == inode_before
