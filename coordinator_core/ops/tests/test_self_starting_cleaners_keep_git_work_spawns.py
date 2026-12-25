"""No cleaner that starts by itself deletes a clone whose commits exist only there, in any folder it cleans."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from coordinator_core.ops import prune_claude_temp, repo_byproduct_policy, repo_byproduct_prune, repo_scratch_sweep
from coordinator_core.ops.fleet import scratch_hygiene_plan
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SIDECARS = ".coordinator-local/workflow-sidecars"


def _git(cwd: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=T", *args], cwd=str(cwd),
        capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL, **no_console_creationflags(),
    )


def _byproducts(repo: Path) -> None:
    result = repo_byproduct_prune.run_prune(repo, force=True, budget=5.0)
    assert result["ran"] is True, result


def _temp(repo: Path) -> None:
    roots = [
        (repo / space, 2 if space == _SIDECARS else 1, prune_claude_temp.RETENTION_DAYS)
        for space in prune_claude_temp.REPO_SPACES if (repo / space).is_dir()
    ]
    prune_claude_temp.prune("me", roots=roots, repo_root=str(repo), budget_seconds=5.0)


def _hygiene(repo: Path) -> None:
    registry = repo.parent / "registry"
    registry.mkdir()
    for rec in scratch_hygiene_plan.plan_purge(repo, registry_dir=registry):
        if rec["action"] == "would-delete":
            shutil.rmtree(repo / rec["path"])


_BYPRODUCT_FOLDERS = sorted({c.relpath for c in repo_byproduct_policy.CATEGORIES if c.unit_glob == "*"})
_CASES = [
    *((_byproducts, folder) for folder in _BYPRODUCT_FOLDERS),
    *((_temp, f"{space}/owner" if space == _SIDECARS else space) for space in prune_claude_temp.REPO_SPACES),
    (repo_scratch_sweep.sweep_repo_scratch, "scratch"),
    (_hygiene, "scratch"),
    (_hygiene, "state/scratch"),
]


@pytest.mark.parametrize("depth", ["", "deep/er"])
@pytest.mark.parametrize("clean,folder", _CASES, ids=lambda v: v if isinstance(v, str) else v.__name__.strip("_"))
def test_a_clone_with_unpushed_work_stays_and_plain_leftovers_go(tmp_path, monkeypatch, clean, folder, depth) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setattr(repo_byproduct_policy, "CATEGORIES", tuple(
        c.__class__(**{**c.__dict__, "keep_newest": 0}) for c in repo_byproduct_policy.CATEGORIES
    ))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    ignored = {c.gitignore_line for c in repo_byproduct_policy.CATEGORIES} | {"tasks/"}
    (repo / ".gitignore").write_text("\n".join(sorted(ignored)) + "\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "seed")

    clone = repo / folder / "holds-work" / depth
    clone.mkdir(parents=True)
    _git(clone, "init", "-q")
    (clone / "work.txt").write_text("only here\n")
    _git(clone, "add", "work.txt")
    _git(clone, "commit", "-q", "-m", "only here")
    plain = repo / folder / "leftover"
    plain.mkdir()
    (plain / "f.txt").write_text("x\n")
    old = time.time() - 100 * 86400
    for dirpath, dirs, files in os.walk(repo / folder.split("/")[0]):
        for name in dirs + files:
            os.utime(os.path.join(dirpath, name), (old, old))

    clean(repo)

    assert (clone / "work.txt").exists() and (clone / ".git" / "HEAD").exists()
    assert not plain.exists()
