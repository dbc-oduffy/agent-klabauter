"""_remote_env gives a remote git spawn a PATH that resolves a bare `gh` credential helper on POSIX."""

from __future__ import annotations

import os

import pytest

from coordinator_core.git import run as git_run

_POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX PATH augmentation only")


@_POSIX
def test_missing_package_bin_dir_is_appended(monkeypatch, tmp_path):
    helper_dir = tmp_path / "brew-bin"
    helper_dir.mkdir()
    monkeypatch.setattr(git_run, "_POSIX_PACKAGE_BIN_DIRS", (str(helper_dir),))
    merged = git_run._remote_env({"PATH": "/usr/bin", "KEEP": "1"})
    assert merged["PATH"].split(os.pathsep) == ["/usr/bin", str(helper_dir)]
    assert merged["KEEP"] == "1"
    assert merged["GIT_TERMINAL_PROMPT"] == "0"


@_POSIX
def test_none_env_uses_process_path(monkeypatch, tmp_path):
    helper_dir = tmp_path / "brew-bin"
    helper_dir.mkdir()
    monkeypatch.setattr(git_run, "_POSIX_PACKAGE_BIN_DIRS", (str(helper_dir),))
    monkeypatch.setenv("PATH", "/usr/bin")
    assert str(helper_dir) in git_run._remote_env(None)["PATH"].split(os.pathsep)


@_POSIX
def test_present_or_nonexistent_dirs_leave_path_unchanged(monkeypatch, tmp_path):
    helper_dir = tmp_path / "brew-bin"
    helper_dir.mkdir()
    monkeypatch.setattr(
        git_run, "_POSIX_PACKAGE_BIN_DIRS", (str(helper_dir), str(tmp_path / "absent"))
    )
    path = os.pathsep.join(["/usr/bin", str(helper_dir)])
    assert git_run._remote_env({"PATH": path})["PATH"] == path


def test_windows_path_is_untouched(monkeypatch, tmp_path):
    helper_dir = tmp_path / "brew-bin"
    helper_dir.mkdir()
    monkeypatch.setattr(git_run, "_POSIX_PACKAGE_BIN_DIRS", (str(helper_dir),))
    monkeypatch.setattr(git_run.sys, "platform", "win32")
    assert git_run._remote_env({"PATH": "win-path"})["PATH"] == "win-path"
