"""The scratch cleaner keeps a folder whose git repository holds work that exists only there."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import repo_byproduct_prune as prune
from coordinator_core.ops.tests.test_repo_byproduct_prune import NOW, _age, _make_repo, _small_policy, _unit
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _own_git_config(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))


def _git(cwd: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=T", *args], cwd=str(cwd),
        capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL, **no_console_creationflags(),
    )


def _origin(tmp_path: Path) -> Path:
    seed, origin = tmp_path / "seed", tmp_path / "origin.git"
    seed.mkdir()
    _git(seed, "init", "-q")
    (seed / "a.txt").write_text("a\n")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    return origin


def _dirty(clone: Path) -> None:
    (clone / "a.txt").write_text("changed\n")


def _untracked(clone: Path) -> None:
    (clone / "new.txt").write_text("new\n")


def _unpushed(clone: Path) -> None:
    _dirty(clone)
    _git(clone, "commit", "-q", "-am", "only here")


def _damaged(clone: Path) -> None:
    (clone / ".git" / "HEAD").unlink()


def _linked(clone: Path) -> None:
    _git(clone, "worktree", "add", "-q", "--detach", str(clone.parent / "linked"))


@pytest.mark.parametrize("where", ["scratch/u", "scratch/u/deep/er"])
@pytest.mark.parametrize("work", [_dirty, _untracked, _unpushed, _damaged, _linked])
def test_a_clone_with_work_that_exists_only_there_stays(tmp_path, monkeypatch, work, where):
    _small_policy(monkeypatch, keep=0, cap=0)
    root = _make_repo(tmp_path)
    clone = root / where / "clone"
    clone.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", str(_origin(tmp_path)), str(clone))
    work(clone)
    _unit(root, "scratch/old", 100)
    _age(root / "scratch", 100)
    result = prune.run_prune(root, now=NOW, force=True, budget=5.0)
    assert result.get("error") is None and result["ran"] is True, result
    assert (clone / "a.txt").exists()
    assert not (root / "scratch/old").exists()


def test_a_damaged_clone_is_not_answered_for_by_the_repository_around_it(tmp_path, monkeypatch):
    _small_policy(monkeypatch, keep=0)
    root = tmp_path / "outer"
    _git(tmp_path, "clone", "-q", str(_origin(tmp_path)), str(root))
    lines = {c.gitignore_line for c in prune._deps()[1].CATEGORIES}
    (root / ".gitignore").write_text("\n".join(sorted(lines)) + "\n", encoding="utf-8")
    _git(root, "add", ".gitignore")
    _git(root, "commit", "-q", "-m", "ignore")
    _git(root, "push", "-q", "origin", "HEAD")
    clone = root / "scratch" / "clone"
    _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(clone))
    _untracked(clone)
    (clone / ".git" / "objects").rename(tmp_path / "gone")
    _age(root / "scratch", 100)
    prune.run_prune(root, now=NOW, force=True, budget=5.0)
    assert (clone / "new.txt").exists()


def test_a_clean_pushed_clone_still_goes(tmp_path, monkeypatch):
    _small_policy(monkeypatch, keep=0)
    root = _make_repo(tmp_path)
    clone = root / "scratch" / "clone"
    clone.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", str(_origin(tmp_path)), str(clone))
    _age(root / "scratch", 100)
    prune.run_prune(root, now=NOW, force=True, budget=5.0)
    assert not clone.exists()
