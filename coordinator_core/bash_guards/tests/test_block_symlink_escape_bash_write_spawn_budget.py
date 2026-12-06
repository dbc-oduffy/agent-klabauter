"""Spawn budget for ``block_symlink_escape_bash_write``: a verdict costs zero processes.

Asserts nothing about wall clock; the unit is process count (DR-344).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core import machine_profile
from coordinator_core.bash_guards import block_symlink_escape_bash_write as guard

_SPAWNERS = ("spawnv", "spawnve", "spawnl", "spawnle", "spawnlp", "spawnvp", "system")
_INCIDENT = "ln -s $(command -v python3) scratch/e2e/bin/agy && cp /bin/bash scratch/e2e/bin/agy"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "scratch" / "e2e" / "bin").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    stand_in = outside / "python3"
    stand_in.write_text("py")
    monkeypatch.setattr(guard, "_shared_roots", lambda: [])
    monkeypatch.setattr(shutil, "which", lambda name: str(stand_in))
    monkeypatch.setattr(machine_profile, "FLOOR_GUARDS", frozenset(machine_profile.FLOOR_GUARDS | {guard.GUARD_NAME}))
    return repo


def test_guard_check_spawns_nothing_when_spawning_is_forbidden(world: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_a, **_k):
        raise AssertionError("spawn attempted")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    for name in _SPAWNERS:
        if hasattr(os, name):
            monkeypatch.setattr(os, name, forbidden)

    def run(cmd: str):
        return guard.check({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(world)})

    fire = run(_INCIDENT)
    quiet = [run(c) for c in ("mkdir -p scratch/x && cp /bin/bash scratch/x/agy", "echo hi > docs/tmp.txt", "ls -l", "git status")]
    assert fire is not None
    assert all(x is None for x in quiet)
