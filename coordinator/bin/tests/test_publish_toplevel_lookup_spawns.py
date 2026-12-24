"""Per-row root gates ask git for the same few toplevels hundreds of times a round: one
`git rev-parse` per anchor directory, then none."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401

pytestmark = [pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("publish_toplevel_spawns_under_test", _BIN_DIR / "publish.py")
publish = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = publish
_spec.loader.exec_module(publish)


def _count_runs(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    real = subprocess.run

    def spy(cmd, *a, **k):
        calls.append(list(cmd))
        return real(cmd, *a, **k)

    monkeypatch.setattr(publish.subprocess, "run", spy)
    return calls


def test_toplevel_and_prefix_is_one_spawn_then_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / "sub" / "deep").mkdir(parents=True)
    init_repo_from_template(repo)
    publish._ANCHOR_TOPLEVEL_CACHE.clear()
    calls = _count_runs(monkeypatch)
    first = publish._git_toplevel_and_prefix(repo / "sub" / "deep")
    for _ in range(25):
        again = publish._git_toplevel_and_prefix(repo / "sub" / "deep")
    assert len(calls) == 1, calls
    assert first[0].stdout and Path(first[0].stdout).resolve() == repo.resolve()
    assert first[1] == "sub/deep/" == again[1]


def test_unresolvable_anchor_is_not_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    publish._ANCHOR_TOPLEVEL_CACHE.clear()
    outside = tmp_path / "not-a-repo"
    outside.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    result, prefix = publish._git_toplevel_and_prefix(outside)
    assert result.stdout is None and prefix == ""
    assert not publish._ANCHOR_TOPLEVEL_CACHE
