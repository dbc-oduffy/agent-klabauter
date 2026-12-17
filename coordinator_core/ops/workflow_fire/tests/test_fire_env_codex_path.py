"""build_fire_env appends the resolved codex directory to the fired child's PATH."""
from __future__ import annotations

import os
import shutil
import stat
import sys

import pytest

from coordinator_core.codex_runner.resolve import CodexUnavailable
from coordinator_core.ops.workflow_fire import fire

posix_only = pytest.mark.skipif(sys.platform.startswith("win"), reason="user-prefix ladder is POSIX-only")


def _home_with_codex(tmp_path):
    home = tmp_path / "home"
    bindir = home / ".local" / "bin"
    bindir.mkdir(parents=True)
    codex = bindir / "codex"
    codex.write_text("#!/bin/sh\n")
    codex.chmod(codex.stat().st_mode | stat.S_IXUSR)
    return home, bindir


@posix_only
def test_codex_dir_appended_when_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "sh"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    home, bindir = _home_with_codex(tmp_path)

    env = fire.build_fire_env({"PATH": "/usr/bin:/bin", "HOME": str(home)})

    entries = env["PATH"].split(os.pathsep)
    assert entries[-1] == str(bindir)
    assert entries[1:3] == ["/usr/bin", "/bin"]
    assert shutil.which("codex", path=env["PATH"]) == str(bindir / "codex")


@posix_only
def test_codex_dir_not_duplicated_when_present(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "sh"))
    home, bindir = _home_with_codex(tmp_path)
    base = os.pathsep.join([str(bindir), "/usr/bin"])

    env = fire.build_fire_env({"PATH": base, "HOME": str(home)})

    assert env["PATH"].split(os.pathsep).count(str(bindir)) == 1


def test_codex_unavailable_leaves_path_unchanged(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "sh"))
    import coordinator_core.codex_runner.resolve as resolve

    def _miss(*a, **k):
        raise CodexUnavailable("none")

    monkeypatch.setattr(resolve, "resolve_codex", _miss)

    env = fire.build_fire_env({"PATH": "/usr/bin"})

    assert env["PATH"] == os.pathsep.join([str(tmp_path / "sh" / "bin"), "/usr/bin"])
