"""A failed push whose local-only commits all duplicate upstream is behind, not failing."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.git.run import GitResult
from coordinator_core.hooks.auto_push import log_failure
from coordinator_core.warm import push_background, push_cadence
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(cwd, *args) -> str:
    return git_setup.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _commit(root: Path, name: str, body: str) -> None:
    (root / name).write_text(body, encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-m", f"add {name}")


def _clone(tmp_path: Path, bare: Path, name: str) -> Path:
    root = tmp_path / name
    _git(tmp_path, "clone", str(bare), str(root))
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    return root


@pytest.fixture
def diverged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """`recv` holds one commit that origin also carries (as a different sha) and is behind."""
    push_cadence.reset_cadence_for_test()
    monkeypatch.setattr(push_cadence, "machine_profile", lambda: "author")
    monkeypatch.setattr(
        push_cadence, "launch_push_job", lambda root: pytest.fail("a test reached launch_push_job")
    )
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    _git(tmp_path, "init", "-b", "main", str(seed))
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "t")
    _git(seed, "remote", "add", "origin", str(bare))
    _commit(seed, "base.txt", "base\n")
    _git(seed, "push", "origin", "main")
    recv = _clone(tmp_path, bare, "recv")
    _commit(seed, "dup.txt", "dup\n")
    _commit(seed, "more.txt", "more\n")
    _git(seed, "push", "origin", "main")
    _commit(recv, "dup.txt", "dup\n")
    # Its own message: the same tree, identity and second would repeat the upstream sha.
    _git(recv, "commit", "--amend", "-m", "add dup.txt locally")
    _git(recv, "fetch", "origin")

    pushes: list = []
    monkeypatch.setattr(
        push_cadence, "push_refspec", lambda *a, **k: pushes.append(a)
    )
    alerts: list = []
    monkeypatch.setattr(
        push_cadence, "_alert_persistent_failure", lambda root, streak: alerts.append(streak)
    )
    monkeypatch.setattr(push_cadence, "log_failure", lambda *a, **k: None)
    yield recv, alerts, pushes
    push_cadence.reset_cadence_for_test()


def _write_record(root: Path, state: str = push_background.STATE_FAILED) -> None:
    """A job record bound to HEAD; a sweep consumes it, so write one before each sweep."""
    push_background._write_job(root, {
        "state": state,
        "sha": _git(root, "rev-parse", "HEAD"),
        "branch": "main",
        "attempt": 3,
        "last_stderr": "merge conflicts with origin/main",
    })


def _sweep_failed_job(root: Path) -> str:
    _write_record(root)
    return push_cadence._sweep_one(root)


def _three_sweeps(root: Path) -> list:
    results = []
    for _ in range(push_cadence.PERSISTENT_FAILURE_STREAK):
        result = _sweep_failed_job(root)
        push_cadence._note_sweep_result(root, result)
        results.append(result)
    return results


def _spy_git(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    real = push_cadence.run_git

    def _spy(args, **kw):
        calls.append(list(args))
        return real(args, **kw)

    monkeypatch.setattr(push_cadence, "run_git", _spy)
    return calls


def _failure_log(root: Path) -> str:
    path = root / ".git" / "push-failures.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_duplicate_only_branch_is_behind_and_never_alerts(diverged) -> None:
    recv, alerts, pushes = diverged
    refs = _git(recv, "show-ref", "--head")
    assert _git(recv, "cherry", "origin/main", "main").startswith("-")

    assert _three_sweeps(recv) == ["behind"] * push_cadence.PERSISTENT_FAILURE_STREAK

    assert pushes == []
    assert alerts == []
    assert recv not in push_cadence._backoff
    assert push_background.read_push_job(recv) is None
    assert _git(recv, "show-ref", "--head") == refs


def test_one_real_unpushed_commit_beside_a_duplicate_still_alerts(diverged) -> None:
    recv, alerts, _ = diverged
    _commit(recv, "real.txt", "real\n")
    assert "+ " in _git(recv, "cherry", "origin/main", "main")

    assert _three_sweeps(recv) == ["failed"] * push_cadence.PERSISTENT_FAILURE_STREAK

    assert alerts == [push_cadence.PERSISTENT_FAILURE_STREAK]


def test_local_only_merge_commit_stays_failed(diverged) -> None:
    recv, _, _ = diverged
    _git(recv, "checkout", "-b", "side", "origin/main~2")
    _commit(recv, "more.txt", "more\n")
    _git(recv, "checkout", "main")
    _git(recv, "merge", "--no-ff", "--no-edit", "side")
    listed = _git(recv, "cherry", "origin/main", "main").splitlines()
    assert listed and all(line.startswith("-") for line in listed)

    assert _sweep_failed_job(recv) == "failed"


def test_missing_tracking_ref_stays_failed(diverged) -> None:
    recv, alerts, _ = diverged
    _git(recv, "update-ref", "-d", "refs/remotes/origin/main")

    assert _sweep_failed_job(recv) == "failed"


@pytest.mark.parametrize("broken", ["cherry", "rev-list"])
def test_git_error_stays_failed(diverged, monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    recv, _, _ = diverged
    real = push_cadence.run_git

    def _fail(args, **kw):
        if args[2] == broken:
            return GitResult(returncode=-1, stdout="", stderr="", timed_out=True)
        return real(args, **kw)

    monkeypatch.setattr(push_cadence, "run_git", _fail)

    assert _sweep_failed_job(recv) == "failed"


def test_cherry_runs_once_per_flagged_branch(diverged, monkeypatch: pytest.MonkeyPatch) -> None:
    recv, _, _ = diverged
    _commit(recv, "real.txt", "real\n")
    _commit(recv, "real2.txt", "real2\n")
    calls = _spy_git(monkeypatch)

    _sweep_failed_job(recv)

    assert [a[2] for a in calls] == ["cherry"]


def test_no_git_runs_for_a_job_that_did_not_fail(diverged, monkeypatch: pytest.MonkeyPatch) -> None:
    recv, _, _ = diverged
    calls = _spy_git(monkeypatch)
    _write_record(recv, push_background.STATE_PUSHED)

    assert push_cadence._sweep_one(recv) == "pushed"
    assert calls == []


def test_only_a_real_failure_logs_a_row(diverged, monkeypatch: pytest.MonkeyPatch) -> None:
    recv, _, _ = diverged
    monkeypatch.setattr(push_cadence, "log_failure", log_failure)

    assert _sweep_failed_job(recv) == "behind"
    assert "PUSH FAILED" not in _failure_log(recv)

    _commit(recv, "real.txt", "real\n")
    assert _sweep_failed_job(recv) == "failed"
    assert "PUSH FAILED" in _failure_log(recv)


@pytest.mark.parametrize(
    "unpushed, expected_alerts",
    [(False, []), (True, [push_cadence.PERSISTENT_FAILURE_STREAK])],
)
def test_sweep_repos_alerts_only_for_an_unpushed_commit(
    diverged, unpushed: bool, expected_alerts: list
) -> None:
    recv, alerts, _ = diverged
    if unpushed:
        _commit(recv, "real.txt", "real\n")
    # One failure short of the alert, with no skip left to serve.
    push_cadence._backoff[recv] = [push_cadence.PERSISTENT_FAILURE_STREAK - 1, 0]
    _write_record(recv)

    push_cadence.sweep_repos([recv])

    assert push_background.read_push_job(recv) is None
    assert alerts == expected_alerts
    assert (recv in push_cadence._backoff) is unpushed
