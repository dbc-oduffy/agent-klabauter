"""`reconcile.bind_conflict_paths` binds a real conflicted merge's unmerged paths in a scratch clone."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.testing import git_setup
from coordinator_core.git import reconcile_manifest as rm
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import reconcile_bind_conflict_paths as op

pytestmark = pytest.mark.spawns_process


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd), capture_output=True, text=True, check=check,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _conflicted(base: Path) -> Path:
    """A repo whose `git merge other` stops on a conflict in a.txt and b.txt, with c.txt clean on both sides."""
    repo = base / "clone"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    for name in ("a.txt", "b.txt", "c.txt"):
        (repo / name).write_text("one\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "other")
    (repo / "a.txt").write_text("other\n")
    (repo / "b.txt").write_text("other\n")
    (repo / "d.txt").write_text("new\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "other")
    _git(repo, "checkout", "-q", "main")
    (repo / "a.txt").write_text("main\n")
    (repo / "b.txt").write_text("main\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "main")
    _git(repo, "merge", "other", check=False)
    return repo


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "scratch_root"
    root.mkdir()
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(root))
    return root


def test_binds_exactly_the_unmerged_paths(scratch: Path) -> None:
    repo = _conflicted(scratch)
    expected = sorted(_git(repo, "diff", "--name-only", "--diff-filter=U").stdout.split())
    out = op._handler({"repo_root": str(repo)})
    assert out["outcome"] == rm.OUTCOME_CONFLICT_OPEN == "RECONCILE-CONFLICT-OPEN"
    assert out["paths"] == expected == ["a.txt", "b.txt"]
    assert out["merge_head"] == rm.live_merge_head(repo)
    assert Path(out["manifest_path"]) == rm.manifest_path(repo)
    manifest = rm.read(repo)
    assert manifest is not None and manifest.paths == ("a.txt", "b.txt") and manifest.branch == "main"


def test_receipt_voids_when_the_merge_aborts(scratch: Path) -> None:
    repo = _conflicted(scratch)
    op._handler({"repo_root": str(repo)})
    assert rm.read(repo) is not None
    _git(repo, "merge", "--abort")
    assert rm.read(repo) is None


def test_refuses_outside_scratch_root_and_writes_nothing(scratch: Path, tmp_path: Path) -> None:
    repo = _conflicted(tmp_path / "elsewhere")
    out = op._handler({"repo_root": str(repo)})
    assert out["outcome"] == op.REFUSAL_NOT_SCRATCH and out["bound"] is False
    assert not rm.manifest_path(repo).exists()


def test_unset_key_refuses_naming_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV, raising=False)
    monkeypatch.setattr(run_scratch, "configured", lambda key: None)
    repo = _conflicted(tmp_path)
    out = op._handler({"repo_root": str(repo)})
    assert out["outcome"] == op.REFUSAL_NOT_SCRATCH and "paths.scratch_root" in out["reason"]
    assert not rm.manifest_path(repo).exists()


def test_refuses_without_a_live_merge(scratch: Path) -> None:
    repo = _conflicted(scratch)
    _git(repo, "merge", "--abort")
    out = op._handler({"repo_root": str(repo)})
    assert out["outcome"] == op.REFUSAL_NO_MERGE
    assert not rm.manifest_path(repo).exists()


def test_refuses_when_no_path_is_unmerged(scratch: Path) -> None:
    repo = _conflicted(scratch)
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text("resolved\n")
    _git(repo, "add", "-A")
    assert rm.live_merge_head(repo) is not None
    out = op._handler({"repo_root": str(repo)})
    assert out["outcome"] == op.REFUSAL_NO_UNMERGED
    assert not rm.manifest_path(repo).exists()


def test_a_missing_directory_is_a_validation_error(scratch: Path) -> None:
    with pytest.raises(CallerFacingValidationError):
        op._handler({"repo_root": str(scratch / "absent")})
