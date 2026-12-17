"""Tests for coordinator_core.fs_live_use against a real child process holding a file."""

from __future__ import annotations

import os
import subprocess
import sys
import time

from coordinator_core import fs_live_use

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_HOLDER = (
    "import sys,time\n"
    "f=open(sys.argv[1],'rb')\n"
    "if sys.platform!='win32':\n import fcntl;fcntl.flock(f,fcntl.LOCK_SH)\n"
    "print('ready',flush=True)\n"
    "time.sleep(60)\n"
)


def _hold(path):
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(path)],
        stdout=subprocess.PIPE,
        creationflags=_NO_WINDOW,
    )
    assert proc.stdout.readline().strip() == b"ready"
    return proc


def _release(proc):
    proc.kill()
    proc.wait()


def test_unheld_file_is_free(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x")
    assert fs_live_use.probe_path(f) == fs_live_use.FREE
    assert f.read_text() == "x"


def test_held_file_is_in_use_then_free_after_release(tmp_path):
    f = tmp_path / "held.bin"
    f.write_bytes(b"x")
    proc = _hold(f)
    try:
        assert fs_live_use.probe_path(f) == fs_live_use.IN_USE
    finally:
        _release(proc)
    deadline = time.monotonic() + 5
    while fs_live_use.probe_path(f) != fs_live_use.FREE and time.monotonic() < deadline:
        time.sleep(0.05)
    assert fs_live_use.probe_path(f) == fs_live_use.FREE


def test_directory_reported_by_its_files(tmp_path):
    d = tmp_path / "d"
    (d / "sub").mkdir(parents=True)
    free = d / "sub" / "free.txt"
    free.write_text("x")
    assert fs_live_use.probe_path(d) == fs_live_use.FREE
    held = d / "held.bin"
    held.write_bytes(b"x")
    proc = _hold(held)
    try:
        assert fs_live_use.probe_path(d) == fs_live_use.IN_USE
    finally:
        _release(proc)


def test_missing_path_is_unknown_and_nothing_created(tmp_path):
    p = tmp_path / "nope"
    assert fs_live_use.probe_path(p) == fs_live_use.UNKNOWN
    assert not p.exists()


def test_cli_from_foreign_cwd_prints_verdicts_and_exits_zero(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x")
    root = fs_live_use.__file__.rsplit("coordinator_core", 1)[0]
    out = subprocess.run(
        [sys.executable, "-m", "coordinator_core.fs_live_use", str(f)],
        cwd=str(tmp_path),
        env={**os.environ, "PYTHONPATH": root},
        capture_output=True,
        text=True,
        creationflags=_NO_WINDOW,
    )
    assert out.returncode == 0
    assert out.stdout.split()[0] == "free"
