"""A worktree freeze over hundreds of paths never builds a git argv past the Windows command-line cap.

4bfba2's review prep froze 646 paths in one `git diff` argv; CreateProcess refused it and git
"exited -1" with no stderr, twice, halting the run unreviewed.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import coordinator_core.ops.review_freeze_diff as review_freeze_diff
from coordinator_core.git.run import GitResult
from coordinator_core.ops.review_freeze_diff import FreezeGitError, _freeze_diff_worktree, freeze_diff
from coordinator_core.testing import git_setup
import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_WINDOWS_CMDLINE_CAP = 32767


def _git(args: list[str], cwd: Path) -> None:
    git_setup.run(["git", *args], cwd=cwd, check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _repo_with_paths(tmp_path: Path, count: int) -> tuple[Path, str, list[str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "t@t"], repo)
    _git(["config", "user.name", "t"], repo)
    _git(["config", "core.longpaths", "true"], repo)
    deep = "a_fairly_long_directory_name/" * 6
    paths = [f"{deep}file_{i:04d}_with_a_long_name.txt" for i in range(count)]
    for p in paths:
        (repo / p).parent.mkdir(parents=True, exist_ok=True)
        (repo / p).write_text("v1\n", encoding="utf-8", newline="\n")
    _git(["add", "-A"], repo)
    _git(["commit", "-qm", "base"], repo)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
    for p in paths:
        (repo / p).write_text("v2\n", encoding="utf-8", newline="\n")
    return repo, base, paths


def test_worktree_freeze_of_500_long_paths_batches_every_spawn_under_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base, paths = _repo_with_paths(tmp_path, 500)
    assert all(len(p) >= 150 for p in paths)
    real = review_freeze_diff._git
    calls: list[list[str]] = []

    def spy(argv, **kw):
        calls.append(list(argv))
        return real(argv, **kw)

    monkeypatch.setattr(review_freeze_diff, "_git", spy)
    out = freeze_diff(repo, base, "many", paths=paths, worktree=True)
    assert out.get("error") is None, out
    assert len(calls) > 1
    assert max(sum(len(a) + 1 for a in c) for c in calls) < _WINDOWS_CMDLINE_CAP
    diff = Path(out["diff_path"]).read_text(encoding="utf-8")
    assert all(f"b/{p}" in diff for p in paths)


def test_forced_spawn_failure_names_cause_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base, paths = _repo_with_paths(tmp_path, 3)

    def no_exe(*a, **kw):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "Popen", no_exe)
    with pytest.raises(FreezeGitError) as exc:
        _freeze_diff_worktree(repo, base, "spawnfail", paths)
    assert exc.value.cause == "spawn" and exc.value.returncode == 127
    assert "cause spawn" in str(exc.value)


def test_timed_out_spawn_names_cause_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base, paths = _repo_with_paths(tmp_path, 3)
    monkeypatch.setattr(
        review_freeze_diff, "run_git",
        lambda *a, **kw: GitResult(returncode=-1, stdout="", stderr="", timed_out=True),
    )
    with pytest.raises(FreezeGitError) as exc:
        _freeze_diff_worktree(repo, base, "timeoutfail", paths)
    assert exc.value.cause == "timeout" and "cause timeout" in str(exc.value)


@pytest.mark.parametrize(
    "result,cause",
    [
        (GitResult(0, "", "", False), "ok"),
        (GitResult(128, "", "fatal: bad", False), "exit"),
        (GitResult(-9, "", "", False), "killed"),
        (GitResult(0xC0000005, "", "", False), "killed"),
        (GitResult(127, "", "", False), "spawn"),
        (GitResult(-1, "", "", True), "timeout"),
    ],
)
def test_git_result_cause_classification(result: GitResult, cause: str) -> None:
    assert result.cause == cause
