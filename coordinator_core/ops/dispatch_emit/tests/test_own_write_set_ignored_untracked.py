"""`_own_write_set` drops declared paths git ignores and the index does not track; tracked and
un-ignored paths stay."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import run_write_set


pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(root, *args):
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root,
        check=True,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _repo(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("*.scratch\n")
    (tmp_path / "tracked.scratch").write_text("v1")
    (tmp_path / "base.txt").write_text("v1")
    _git(tmp_path, "add", ".gitignore", "base.txt")
    _git(tmp_path, "add", "-f", "tracked.scratch")
    _git(tmp_path, "commit", "-q", "-m", "init")
    (tmp_path / "loose.scratch").write_text("x")
    (tmp_path / "plain.txt").write_text("x")
    return tmp_path


def test_own_write_set_drops_only_ignored_untracked(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    declared = ["loose.scratch", "tracked.scratch", "plain.txt", "base.txt"]
    monkeypatch.setattr(run_write_set, "run_write_set_full", lambda *_a, **_k: (declared, {}))
    assert cov._own_write_set(root, "r") == frozenset({"tracked.scratch", "plain.txt", "base.txt"})


def test_own_write_set_unknown_set_stays_empty(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("x")

    monkeypatch.setattr(run_write_set, "run_write_set_full", boom)
    assert cov._own_write_set(_repo(tmp_path), "r") == frozenset()
