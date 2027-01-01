"""Liveness stamping by git maintenance with the percolate preflight module unavailable."""

import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.git import git_state
from coordinator_core.testing import git_setup
from coordinator_core.git.run import GitResult
from coordinator_core.ops import git_maintenance as gm
from coordinator_core.ops.ceremony.housekeeping_liveness import (
    GIT_MAINTENANCE,
    STATUS_FRESH,
    liveness_path,
    liveness_status,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

_SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture(autouse=True)
def _hidden_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import pack_deletion_pause

    monkeypatch.setattr(pack_deletion_pause, "PACK_DELETION_PAUSED", False)
    monkeypatch.setitem(sys.modules, "coordinator_core.percolate.source_preflight", None)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return git_setup.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        **no_console_creationflags(),
    )


def _repo(tmp_path: Path, commit: bool = True) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "maintenance.prefetch.enabled", "false")
    if commit:
        _git(repo, "commit", "-q", "--allow-empty", "-m", "seed")
    return repo


def _run_handler(repo: Path) -> dict:
    reply = gm._git_maintenance({"tier": "daily", "heavy": False, "repo": str(repo)})
    assert reply["ok"] is True and reply["ran"] is True, reply
    return reply


def _liveness_file(repo: Path) -> Path:
    return liveness_path(str(repo))


def _trailer_message() -> str:
    return (
        "publish\n\n"
        f"{git_state.PUBLISH_TRAILER_ROUND}: r1\n"
        f"{git_state.PUBLISH_TRAILER_SOURCE_HEAD}: {_SHA}\n"
    )


def test_handler_stamps_an_ordinary_repo_without_the_preflight_module(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    _run_handler(repo)

    assert liveness_status(str(repo), [GIT_MAINTENANCE])[GIT_MAINTENANCE] == STATUS_FRESH


def test_handler_stamps_a_repo_with_no_commits(tmp_path: Path) -> None:
    repo = _repo(tmp_path, commit=False)

    _run_handler(repo)

    assert _liveness_file(repo).is_file()


def test_trailer_stamped_mirror_is_never_stamped(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "commit", "-q", "--allow-empty", "-m", _trailer_message())

    _run_handler(repo)

    assert not _liveness_file(repo).exists()


def test_subject_suffix_mirror_is_never_stamped(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "commit", "-q", "--allow-empty", "-m", f"publish [source-head {_SHA}]")

    _run_handler(repo)

    assert not _liveness_file(repo).exists()


def test_a_stamp_behind_later_unstamped_commits_still_marks_a_mirror(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "commit", "-q", "--allow-empty", "-m", _trailer_message())
    for n in range(3):
        _git(repo, "commit", "-q", "--allow-empty", "-m", f"later {n}")

    _run_handler(repo)

    assert not _liveness_file(repo).exists()


@pytest.mark.parametrize(
    "failure",
    [
        GitResult(returncode=-1, stdout="", stderr="", timed_out=True),
        GitResult(returncode=128, stdout="", stderr="fatal: unsafe repository", timed_out=False),
    ],
)
def test_unreadable_history_stamps_nothing_and_does_not_fail_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: GitResult
) -> None:
    repo = _repo(tmp_path)
    real = gm.run_git
    log_spawns = []

    def fake(args, *a, **kw):
        if args and args[0] == "log":
            log_spawns.append(args)
            return failure
        return real(args, *a, **kw)

    monkeypatch.setattr(gm, "run_git", fake)

    _run_handler(repo)

    assert not _liveness_file(repo).exists()
    assert len(log_spawns) == 1

    monkeypatch.setattr(gm, "run_git", real)
    _run_handler(repo)
    assert _liveness_file(repo).is_file()


def test_a_failing_stamp_never_fails_a_successful_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)

    def boom(repo_path: Path):
        raise RuntimeError("mirror check exploded")

    monkeypatch.setattr(gm, "_is_publish_mirror", boom)

    _run_handler(repo)

    assert not _liveness_file(repo).exists()


def test_the_mirror_check_spends_one_git_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    real = gm.run_git
    calls = []

    def counting(args, *a, **kw):
        calls.append(list(args))
        return real(args, *a, **kw)

    monkeypatch.setattr(gm, "run_git", counting)

    assert gm._is_publish_mirror(repo) is False
    assert len(calls) == 1
    # invariant: the walk is capped in commits; `--grep` would read an unstamped repo's whole history to fill its count.
    assert calls[0][:3] == ["log", "-n", gm._MIRROR_STAMP_WINDOW] and "--grep" not in calls[0]
