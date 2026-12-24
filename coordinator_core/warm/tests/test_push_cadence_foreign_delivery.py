"""Named-branch push arm: push_cadence.note_foreign_delivery."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.ceremony.git_native import GitResult
from coordinator_core.testing import git_setup
from coordinator_core.warm import push_cadence
from pathlib import Path

BRANCH = "work/m/2026-10-10"

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(cwd, *args) -> str:
    return git_setup.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch):
    push_cadence.reset_cadence_for_test()
    monkeypatch.setattr(push_cadence, "machine_profile", lambda: "author")
    yield
    push_cadence.reset_cadence_for_test()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    root = tmp_path / "recv"
    _git(tmp_path, "init", "-b", "main", str(root))
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "a.txt").write_text("a")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-m", "base")
    _git(root, "remote", "add", "origin", str(bare))
    _git(root, "push", "origin", "main")
    _git(root, "branch", BRANCH)
    return root, bare


def _tick() -> bool:
    return push_cadence.on_idle_tick(
        served_repos=lambda: [], clock=lambda: 0.0, interval_secs=0.0
    ) or push_cadence.on_idle_tick(
        served_repos=lambda: [], clock=lambda: 1.0, interval_secs=0.0
    )


def test_unpushed_day_branch_reaches_origin(repo) -> None:
    root, bare = repo
    push_cadence.note_foreign_delivery(root, BRANCH)
    assert _tick()
    assert _git(bare, "rev-parse", f"refs/heads/{BRANCH}") == _git(root, "rev-parse", BRANCH)
    assert push_cadence.foreign_deliveries() == []


def test_main_is_never_pushed(repo) -> None:
    root, bare = repo
    (root / "b.txt").write_text("b")
    _git(root, "add", "b.txt")
    _git(root, "commit", "-m", "more")
    before = _git(bare, "rev-parse", "refs/heads/main")
    push_cadence.note_foreign_delivery(root, "main")
    _tick()
    assert _git(bare, "rev-parse", "refs/heads/main") == before
    assert push_cadence.foreign_deliveries() == []


def test_up_to_date_pair_is_dropped_with_zero_spawns(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _bare = repo
    push_cadence.note_foreign_delivery(root, BRANCH)
    _tick()
    push_cadence.note_foreign_delivery(root, BRANCH)

    def _boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    push_cadence._sweep_foreign(deadline=1e9, clock=lambda: 0.0)
    assert push_cadence.foreign_deliveries() == []


def test_non_author_profile_pushes_nothing(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root, bare = repo
    monkeypatch.setattr(push_cadence, "machine_profile", lambda: "consumer")
    push_cadence.note_foreign_delivery(root, BRANCH)
    push_cadence._sweep_foreign(deadline=1e9, clock=lambda: 0.0)
    assert push_cadence.foreign_deliveries() == [(root, BRANCH)]
    refs = _git(bare, "for-each-ref", f"refs/heads/{BRANCH}")
    assert refs == ""


def test_deadline_shorter_than_ceiling_defers_push(repo) -> None:
    root, bare = repo
    push_cadence.note_foreign_delivery(root, BRANCH)
    push_cadence._sweep_foreign(deadline=0.0, clock=lambda: 0.0)
    assert push_cadence.foreign_deliveries() == [(root, BRANCH)]
    assert _git(bare, "for-each-ref", f"refs/heads/{BRANCH}") == ""


def test_resolver_error_does_not_escape_sweep(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _bare = repo

    def _boom(*a, **k):
        raise OSError("config unreadable")

    monkeypatch.setattr(push_cadence, "resolve_push_ceiling", _boom)
    push_cadence.note_foreign_delivery(root, BRANCH)
    push_cadence._sweep_foreign(deadline=1e9, clock=lambda: 0.0)
    assert push_cadence.foreign_deliveries() == [(root, BRANCH)]


def test_rejected_push_stays_registered_and_feeds_detector(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root, bare = repo
    hook = bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    rows = []
    monkeypatch.setattr(push_cadence, "log_failure", lambda *a, **k: rows.append(a))
    push_cadence.note_foreign_delivery(root, BRANCH)
    _tick()
    assert push_cadence.foreign_deliveries() == [(root, BRANCH)]
    assert rows and rows[0][1] == BRANCH


def _reject_hook(bare):
    hook = bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    return hook


def test_a_pair_rejected_max_times_is_dropped(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root, bare = repo
    _reject_hook(bare)
    rows = []
    monkeypatch.setattr(push_cadence, "log_failure", lambda *a, **k: rows.append(a))
    push_cadence.note_foreign_delivery(root, BRANCH)
    for _ in range(push_cadence.FOREIGN_PUSH_MAX_REJECTS - 1):
        _tick()
        assert push_cadence.foreign_deliveries() == [(root, BRANCH)]
    _tick()
    assert push_cadence.foreign_deliveries() == []
    assert len(rows) == push_cadence.FOREIGN_PUSH_MAX_REJECTS


def test_re_registration_resets_the_reject_count(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root, bare = repo
    _reject_hook(bare)
    monkeypatch.setattr(push_cadence, "log_failure", lambda *a, **k: None)
    push_cadence.note_foreign_delivery(root, BRANCH)
    for _ in range(push_cadence.FOREIGN_PUSH_MAX_REJECTS - 1):
        _tick()
    push_cadence.note_foreign_delivery(root, BRANCH)
    for _ in range(push_cadence.FOREIGN_PUSH_MAX_REJECTS - 1):
        _tick()
        assert push_cadence.foreign_deliveries() == [(root, BRANCH)]
    _tick()
    assert push_cadence.foreign_deliveries() == []


def test_transient_failures_never_drop_the_pair(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _bare = repo
    rows = []
    monkeypatch.setattr(push_cadence, "log_failure", lambda *a, **k: rows.append(a))
    push_cadence.note_foreign_delivery(root, BRANCH)
    transient = (
        "fatal: unable to access 'https://x/': Could not resolve host: x",
        "ssh: connect to host x port 22: Connection timed out",
        "fatal: unable to access 'https://x/': Failed to connect: Connection refused",
        "",
    )
    for stderr in transient * 2:
        monkeypatch.setattr(
            push_cadence, "push_refspec",
            lambda *a, _e=stderr, **k: GitResult(returncode=128, stdout="", stderr=_e),
        )
        _tick()
        assert push_cadence.foreign_deliveries() == [(root, BRANCH)]
    assert len(rows) == len(transient) * 2


def test_success_forgets_the_pair_even_if_the_tracking_cas_fails(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _bare = repo
    push_cadence.note_foreign_delivery(root, BRANCH)
    monkeypatch.setattr(push_cadence, "cas_ref", lambda *a, **k: False)
    _tick()
    assert push_cadence.foreign_deliveries() == []
