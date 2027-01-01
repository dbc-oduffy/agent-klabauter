"""``fleet.scratch_hygiene`` keeps an old scratch entry whose git repository holds work that exists only there."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.fleet import scratch_hygiene_plan as plan
from coordinator_core.ops.fleet.tests._scratch_hygiene_fixture import age
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(cwd: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=T", *args], cwd=str(cwd),
        capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL, **no_console_creationflags(),
    )


@pytest.mark.parametrize("root", ["scratch", "state/scratch"])
@pytest.mark.parametrize("work", ["none", "untracked", "unpushed", "damaged"])
def test_only_a_clean_pushed_clone_goes(tmp_path, monkeypatch, work, root):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    seed, origin, repo = tmp_path / "seed", tmp_path / "origin.git", tmp_path / "repo"
    seed.mkdir()
    _git(seed, "init", "-q")
    (seed / "a.txt").write_text("a\n")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    entry = repo / root / "old"
    entry.mkdir(parents=True)
    clone = entry / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    if work == "untracked":
        (clone / "new.txt").write_text("new\n")
    elif work == "unpushed":
        (clone / "a.txt").write_text("changed\n")
        _git(clone, "commit", "-q", "-am", "only here")
    elif work == "damaged":
        (clone / ".git" / "HEAD").unlink()
    age(entry)
    registry = tmp_path / "registry"
    registry.mkdir()
    rec = plan.classify_entry(entry, repo_root=repo, registry_dir=registry)
    if work == "none":
        assert rec["action"] == "would-delete", rec
    else:
        assert rec["action"] == "skipped-live" and rec["reason"].startswith("git-work-only-here:"), rec


@pytest.mark.parametrize("folder", ["benchmark-clones", "throwaway.noindex/repo"])
def test_a_disposable_clone_goes_whatever_it_holds(tmp_path, monkeypatch, folder):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "repo"
    entry = repo / "scratch" / folder / "old"
    entry.mkdir(parents=True)
    _git(entry, "init", "-q")
    (entry / "new.txt").write_text("new\n")
    age(entry)
    registry = tmp_path / "registry"
    registry.mkdir()
    rec = plan.classify_entry(entry, repo_root=repo, registry_dir=registry)
    assert rec["action"] == "would-delete", rec
