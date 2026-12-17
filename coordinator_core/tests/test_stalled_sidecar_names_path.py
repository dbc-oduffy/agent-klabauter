"""A stalled lock-sidecar open names the sidecar path (or the filename when mkdir stalled) and a recovery step."""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from coordinator_core import locked_write
from coordinator_core.locked_write import LockTimeout, _open_sidecar_bounded


def test_stalled_open_names_resolved_path_and_recovery(tmp_path):
    release = threading.Event()
    real = locked_write._os_open

    def _blocked(path, flags, share_delete=False):
        release.wait(5)
        return real(path, flags, share_delete)

    orig = locked_write._os_open
    locked_write._os_open = _blocked
    try:
        with pytest.raises(LockTimeout) as info:
            _open_sidecar_bounded(lambda: tmp_path, "abc.lock", os.O_RDWR | os.O_CREAT, 0, deadline=0.2)
    finally:
        release.set()
        locked_write._os_open = orig
    msg = str(info.value)
    assert str(tmp_path / "abc.lock") in msg
    assert "filesystem stalled" in msg
    assert "recovery:" in msg
    assert "not yet resolved" not in msg


def test_stalled_mkdir_names_filename_and_unresolved_directory(tmp_path):
    release = threading.Event()

    def _stuck_dir() -> Path:
        release.wait(5)
        return tmp_path

    try:
        with pytest.raises(LockTimeout) as info:
            _open_sidecar_bounded(_stuck_dir, "abc.lock", os.O_RDWR | os.O_CREAT, 0, deadline=0.2)
    finally:
        release.set()
    msg = str(info.value)
    assert "abc.lock (directory not yet resolved)" in msg
    assert "filesystem stalled" in msg and "recovery:" in msg
