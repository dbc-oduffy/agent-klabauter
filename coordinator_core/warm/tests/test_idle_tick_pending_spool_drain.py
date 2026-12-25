"""The warm idle tick drains a pending spool entry newer than the repo's last drain end, with no request."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.warm import breadcrumb, idle, lifecycle, server


class _FakeVersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core.warm import recovery_roots

    path = tmp_path / "served"
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    monkeypatch.setattr(recovery_roots, "registered_roots", lambda: frozenset({path}))
    return path


@pytest.fixture
def drained(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.setattr(server, "_run_ask_spool_drain", lambda root: calls.append(root))
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: fn(*a))
    return calls


def _spool(repo: Path, n: int = 1) -> Path:
    path = Path(record.spool_dir(str(repo))) / f"entry{n}{record.PENDING_SUFFIX}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    return path


def test_a_pending_entry_with_no_prior_drain_is_drained_once_and_a_second_tick_starts_none(repo, drained):
    _spool(repo)
    trigger = server._DrainTrigger()
    assert trigger.pending_tick([repo]) is True
    assert drained == [repo]
    assert trigger.pending_tick([repo]) is False
    assert drained == [repo]


def test_an_entry_newer_than_the_last_drain_end_drains_again(repo, drained):
    entry = _spool(repo)
    trigger = server._DrainTrigger()
    trigger.pending_tick([repo])
    future = time.time() + 60.0
    os.utime(entry, (future, future))
    assert trigger.pending_tick([repo]) is True
    assert len(drained) == 2


def test_an_entry_older_than_the_last_drain_end_never_re_kicks(repo, drained):
    entry = _spool(repo)
    trigger = server._DrainTrigger()
    trigger.maybe_drain(repo, force=True)
    past = trigger._last_end[str(repo)] - 60.0
    os.utime(entry, (past, past))
    drained.clear()
    assert trigger.pending_tick([repo]) is False
    assert drained == []


def test_a_repo_with_no_pending_entry_is_not_drained(repo, drained):
    assert server._DrainTrigger().pending_tick([repo]) is False
    assert drained == []


def test_a_repo_with_a_running_drain_is_skipped(repo, drained):
    _spool(repo)
    trigger = server._DrainTrigger()
    trigger._running.add(str(repo))
    assert trigger.pending_tick([repo]) is False
    assert drained == []


def test_a_recovery_ineligible_repo_does_not_report_a_started_drain(tmp_path, drained):
    plain = tmp_path / "unregistered"
    plain.mkdir()
    _spool(plain)
    assert server._DrainTrigger().pending_tick([plain]) is False
    assert drained == []


def test_one_repo_raising_leaves_the_others_their_kick(repo, tmp_path, drained, monkeypatch):
    _spool(repo)
    trigger = server._DrainTrigger()
    real = trigger._newest_pending

    def flaky(root):
        if root == "boom":
            raise RuntimeError("scan failed")
        return real(root)

    monkeypatch.setattr(trigger, "_newest_pending", flaky)
    assert trigger.pending_tick(["boom", repo]) is True
    assert drained == [repo]


def test_the_tick_spawns_nothing_in_thread(repo, monkeypatch):
    _spool(repo)
    trigger = server._DrainTrigger()
    spawned: list = []
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: spawned.append(fn))

    def forbidden(*args, **kwargs):
        raise AssertionError("the pending tick spawned a process")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    assert trigger.pending_tick([repo]) is True
    assert len(spawned) == 1


@pytest.fixture
def ctx(tmp_path: Path, repo, monkeypatch: pytest.MonkeyPatch):
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    monkeypatch.setattr(idle, "should_demote", lambda **kwargs: False)
    monkeypatch.setattr(idle, "demote_if_idle", lambda **kwargs: None)
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda root=None: tmp_path / "svc")
    monkeypatch.setattr(server._ServerContext, "served_repos", lambda self: [repo])
    monkeypatch.setattr(drain, "held_tick", lambda repos, kick: False)
    yield server._ServerContext(name="pipe-pending", sid="sid-pending", version_state=_FakeVersionState(), engine_root=tmp_path)
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


def test_the_server_idle_tick_drains_a_pending_entry_once_and_marks_activity(ctx, repo, drained, monkeypatch):
    marks: list = []
    monkeypatch.setattr(idle, "mark_invocation", lambda: marks.append(1))
    _spool(repo)
    ctx._idle_tick()
    assert drained == [repo] and marks
    marks.clear()
    ctx._idle_tick()
    assert drained == [repo] and not marks


@pytest.mark.parametrize("state", ["free", "held", "unregistered"])
def test_the_tick_also_drains_a_recorded_repo_that_sent_no_request_since_the_server_started(
    ctx, repo, tmp_path, drained, monkeypatch, state
):
    """The unlanded-ask leg writes resumes for served plus recorded repos; undrained, they waited for the next request there."""
    from coordinator_core.ops.dispatch_emit import stranded_wait
    from coordinator_core.warm import recovery_roots

    quiet = tmp_path / "quiet"
    (quiet / ".git").mkdir(parents=True)
    (quiet / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    known = {repo} if state == "unregistered" else {repo, quiet}
    monkeypatch.setattr(recovery_roots, "registered_roots", lambda: frozenset(known))
    roster = tmp_path / "roster.json"
    roster.write_text(json.dumps({"repos": [str(quiet)]}), encoding="utf-8")
    monkeypatch.setattr(stranded_wait, "_roster_path", lambda: roster)
    _spool(quiet)
    if state == "held":
        (quiet / ".coordinator-local" / "automatic-recovery.hold").write_text("", encoding="utf-8")
    ctx._idle_tick()
    ctx._idle_tick()
    assert drained == ([quiet] if state == "free" else [])
