"""A failed push whose local-only commits all duplicate upstream is behind, not failing."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.warm import push_cadence

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(cwd, *args) -> str:
    return subprocess.run(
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


class _FailedOutcome:
    failed = ["merge conflicts with origin/main"]
    unconfirmed: list = []
    acted: list = []
    attempts = 3


@pytest.fixture
def diverged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """`recv` holds one commit that origin also carries (as a different sha) and is behind."""
    push_cadence.reset_cadence_for_test()
    monkeypatch.setattr(push_cadence, "machine_profile", lambda: "author")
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
    _git(recv, "fetch", "origin")

    monkeypatch.setattr(push_cadence, "push_outstanding", lambda root, **kw: _FailedOutcome())
    pushes: list = []
    monkeypatch.setattr(
        push_cadence, "push_refspec", lambda *a, **k: pushes.append(a), raising=False
    )
    alerts: list = []
    monkeypatch.setattr(
        push_cadence, "_alert_persistent_failure", lambda root, streak: alerts.append(streak)
    )
    monkeypatch.setattr(push_cadence, "log_failure", lambda *a, **k: None)
    yield recv, alerts, pushes
    push_cadence.reset_cadence_for_test()


def _three_sweeps(root: Path) -> list:
    results = []
    for _ in range(push_cadence.PERSISTENT_FAILURE_STREAK):
        result = push_cadence._sweep_one(root)
        push_cadence._note_sweep_result(root, result)
        results.append(result)
    return results


def test_duplicate_only_branch_is_behind_and_never_alerts(diverged) -> None:
    recv, alerts, _ = diverged
    head = _git(recv, "rev-parse", "HEAD")
    assert _git(recv, "cherry", "origin/main", "main").startswith("-")

    assert _three_sweeps(recv) == ["behind"] * push_cadence.PERSISTENT_FAILURE_STREAK

    assert alerts == []
    assert recv not in push_cadence._backoff
    assert _git(recv, "rev-parse", "HEAD") == head


def test_one_real_unpushed_commit_beside_a_duplicate_still_alerts(diverged) -> None:
    recv, alerts, _ = diverged
    _commit(recv, "real.txt", "real\n")
    assert "+ " in _git(recv, "cherry", "origin/main", "main")

    assert _three_sweeps(recv) == ["failed"] * push_cadence.PERSISTENT_FAILURE_STREAK

    assert alerts == [push_cadence.PERSISTENT_FAILURE_STREAK]


def test_missing_tracking_ref_stays_failed(diverged) -> None:
    recv, alerts, _ = diverged
    _git(recv, "update-ref", "-d", "refs/remotes/origin/main")

    assert push_cadence._sweep_one(recv) == "failed"


def test_cherry_runs_once_per_flagged_branch(diverged, monkeypatch: pytest.MonkeyPatch) -> None:
    recv, _, _ = diverged
    _commit(recv, "real.txt", "real\n")
    _commit(recv, "real2.txt", "real2\n")
    calls: list = []
    real = push_cadence.run_git

    def _spy(args, **kw):
        calls.append(list(args))
        return real(args, **kw)

    monkeypatch.setattr(push_cadence, "run_git", _spy)

    push_cadence._sweep_one(recv)

    assert [a[2] for a in calls] == ["cherry"]
