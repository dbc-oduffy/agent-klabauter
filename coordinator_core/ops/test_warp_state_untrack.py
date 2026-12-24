"""Tests for coordinator_core.ops.warp_state_untrack."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import warp_state_untrack as wsu
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

KEEP = ["state/warp/run-a/halted.json", "state/warp/run-a/run.json", "state/warp/run-b/requirements.md"]
DROP = ["state/warp/run-a/usage.json", "state/warp/run-a/sub/halted.json", "state/warp/run-b/landed.json"]


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _init(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _init(root)
    (root / ".gitignore").write_text("state/warp/\n", encoding="utf-8")
    (root / "other.txt").write_text("o\n", encoding="utf-8")
    for rel in KEEP + DROP:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"content of {rel}\n", encoding="utf-8")
    _git(root, "add", ".gitignore", "other.txt")
    _git(root, "add", "-f", "state/warp")
    _git(root, "commit", "-q", "-m", "base")
    return root


def test_candidates_exclude_allowlisted_and_nested(repo: Path) -> None:
    assert sorted(wsu.untrack_candidates(repo)) == sorted(DROP)


def test_dry_run_changes_nothing(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert wsu.main(["--repo", str(repo)]) == 0
    assert f"untrack_candidates={len(DROP)}" in capsys.readouterr().out
    assert len(_git(repo, "ls-files", "state/warp").split()) == len(KEEP) + len(DROP)


def test_apply_batches_removes_only_non_allowlisted_and_keeps_disk(repo: Path) -> None:
    assert wsu.main(["--repo", str(repo), "--apply", "--batch-size", "2"]) == 0
    assert sorted(_git(repo, "ls-files", "state/warp").split()) == sorted(KEEP)
    for rel in KEEP + DROP:
        assert (repo / rel).read_text(encoding="utf-8") == f"content of {rel}\n"
    assert wsu.apply_untrack(repo, DROP, batch_size=2) == 2
    assert wsu.apply_untrack(repo, [], batch_size=2) == 0


def test_second_clone_pull_then_restore(repo: Path, tmp_path: Path) -> None:
    peer = tmp_path / "peer"
    subprocess.run(
        ["git", "clone", "-q", str(repo), str(peer)], check=True, capture_output=True, **no_console_creationflags()
    )
    (peer / ".gitignore").write_text("state/warp/\n", encoding="utf-8")
    wsu.apply_untrack(repo, wsu.untrack_candidates(repo), batch_size=2)
    _git(repo, "commit", "-q", "-m", "untrack")
    sha = _git(repo, "rev-parse", "HEAD").strip()

    _git(peer, "pull", "-q", "origin", "main")
    for rel in DROP:
        assert not (peer / rel).exists()
    # A legacy file the peer rewrote locally would not be removed by the pull; simulate one already present.
    present = peer / DROP[0]
    present.parent.mkdir(parents=True, exist_ok=True)
    present.write_text("local edit\n", encoding="utf-8")

    counts = wsu.restore_from(peer, sha)
    assert counts["removed"] == len(DROP)
    assert counts["restored"] == len(DROP) - 1
    assert counts["present"] == 1
    assert present.read_text(encoding="utf-8") == "local edit\n"
    for rel in DROP[1:]:
        assert (peer / rel).read_text(encoding="utf-8") == f"content of {rel}\n"
    assert sorted(_git(peer, "ls-files", "state/warp").split()) == sorted(KEEP)
    assert _git(peer, "diff", "--cached", "--name-only").strip() == ""
    ignored = _git(peer, "check-ignore", *DROP[1:]).split()
    assert sorted(ignored) == sorted(DROP[1:])
    status = _git(peer, "status", "--porcelain", "--", "state/warp")
    assert status.strip() == ""


def test_restore_cli_prints_counts(repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    wsu.apply_untrack(repo, wsu.untrack_candidates(repo))
    _git(repo, "commit", "-q", "-m", "untrack")
    sha = _git(repo, "rev-parse", "HEAD").strip()
    assert wsu.main(["--repo", str(repo), "--restore-from", sha]) == 0
    assert f"removed={len(DROP)} restored=0 present={len(DROP)}" in capsys.readouterr().out
