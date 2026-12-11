"""resolve_launchable: Windows PATH resolution that never yields a .ps1."""

from __future__ import annotations

import shutil

import pytest

from coordinator_core.win_portability import LaunchableRefusal, resolve_launchable


def _touch(d, *names):
    for n in names:
        (d / n).write_text("")
    return str(d)


def test_cmd_preferred_over_ps1(tmp_path):
    p = _touch(tmp_path, "pnpm.ps1", "pnpm.cmd")
    got = resolve_launchable("pnpm", path=p, windows=True)
    assert got.endswith("pnpm.cmd")


def test_exe_preferred_over_cmd(tmp_path):
    p = _touch(tmp_path, "pnpm.ps1", "pnpm.cmd", "pnpm.exe")
    assert resolve_launchable("pnpm", path=p, windows=True).endswith("pnpm.exe")


def test_ps1_only_refuses_with_remedy(tmp_path):
    p = _touch(tmp_path, "pnpm.ps1")
    with pytest.raises(LaunchableRefusal) as ei:
        resolve_launchable("pnpm", path=p, windows=True)
    msg = str(ei.value)
    assert "pnpm.ps1" in msg and "corepack enable" in msg and "npm i -g pnpm" in msg
    assert isinstance(ei.value, OSError)


def test_cmd_in_later_dir_beats_ps1_in_earlier(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _touch(a, "pnpm.ps1")
    _touch(b, "pnpm.cmd")
    got = resolve_launchable("pnpm", path=f"{a};{b}", windows=True)
    assert got.endswith("pnpm.cmd")


def test_missing_returns_none(tmp_path):
    assert resolve_launchable("pnpm", path=str(tmp_path), windows=True) is None


def test_explicit_ps1_name_refuses(tmp_path):
    p = _touch(tmp_path, "pnpm.ps1")
    with pytest.raises(LaunchableRefusal):
        resolve_launchable("pnpm.ps1", path=p, windows=True)


def test_off_windows_equals_which(tmp_path):
    f = tmp_path / "tool"
    f.write_text("#!/bin/sh\n")
    f.chmod(0o755)
    assert resolve_launchable("tool", path=str(tmp_path), windows=False) == shutil.which(
        "tool", path=str(tmp_path)
    )
    (tmp_path / "other.ps1").write_text("")
    assert resolve_launchable("other", path=str(tmp_path), windows=False) is None
