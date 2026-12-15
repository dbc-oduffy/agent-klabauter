"""Tests for the detached cadence push job: runner state machine against a local bare remote, and the launcher."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.warm import push_background as pb

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
BRANCH = "work/probe"


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, creationflags=_NO_WINDOW, check=True
    )
    return done.stdout.strip()


def _build(base: Path, remote_sleep: float) -> tuple:
    remote = base / "remote.git"
    work = base / "work"
    remote.mkdir()
    work.mkdir()
    _git(remote, "init", "--bare", "-b", "main")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        f"#!{sys.executable.replace(chr(92), '/')}\nimport sys, time\ntime.sleep({remote_sleep})\nsys.exit(0)\n",
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)
    _git(work, "init", "-b", BRANCH)
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    _git(work, "remote", "add", "origin", str(remote))
    _git(work, "config", "push.autoSetupRemote", "true")
    (work / "a.txt").write_text("one\n", encoding="utf-8")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-m", "c1")
    return work, remote


def _remote_head(remote: Path) -> str:
    try:
        return _git(remote, "rev-parse", f"refs/heads/{BRANCH}")
    except subprocess.CalledProcessError:
        return ""


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pb, "_sleep", lambda _s: None)
    monkeypatch.delenv(pb.ATTEMPT_BUDGET_ENV, raising=False)


def test_slow_remote_past_old_ladder_budget_ends_pushed(tmp_path: Path) -> None:
    work, remote = _build(tmp_path, remote_sleep=20)
    assert pb.main(["--repo", str(work)]) == 0
    job = pb.read_push_job(work)
    assert job is not None and job["state"] == pb.STATE_PUSHED
    assert job["pid"] and job["pid_start"]
    assert _remote_head(remote) == _git(work, "rev-parse", "HEAD")


def test_budget_exhausted_ends_queued_with_last_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, remote = _build(tmp_path, remote_sleep=0)
    (remote / "hooks" / "pre-receive").write_text(
        f"#!{sys.executable.replace(chr(92), '/')}\nimport sys, time\ntime.sleep(6)\nsys.exit(1)\n",
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setenv(pb.ATTEMPT_BUDGET_ENV, "3")
    monkeypatch.setattr(pb, "PUSH_JOB_MAX_ATTEMPTS", 2)
    assert pb.main(["--repo", str(work)]) == 0
    job = pb.read_push_job(work)
    assert job is not None and job["state"] == pb.STATE_QUEUED
    assert job["last_stderr"]
    assert job["attempt"] == 2


def test_definitive_reject_ends_failed(tmp_path: Path) -> None:
    work, remote = _build(tmp_path, remote_sleep=0)
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        f"#!{sys.executable.replace(chr(92), '/')}\nimport sys\nsys.stderr.write('rejected by policy\\n')\nsys.exit(1)\n",
        encoding="utf-8",
        newline="\n",
    )
    assert pb.main(["--repo", str(work)]) == 1
    job = pb.read_push_job(work)
    assert job is not None and job["state"] == pb.STATE_FAILED
    assert job["last_stderr"]


def test_nothing_to_push_records_pushed(tmp_path: Path) -> None:
    work, remote = _build(tmp_path, remote_sleep=0)
    assert pb.main(["--repo", str(work)]) == 0
    assert pb.main(["--repo", str(work)]) == 0
    job = pb.read_push_job(work)
    assert job is not None and job["state"] == pb.STATE_PUSHED


def test_read_push_job_absent_is_none(tmp_path: Path) -> None:
    work, _ = _build(tmp_path, remote_sleep=0)
    assert pb.read_push_job(work) is None


def test_launch_writes_launching_and_spawns_without_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, _ = _build(tmp_path, remote_sleep=0)
    calls: list = []
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: calls.append(a) or True)
    assert pb.launch_push_job(work) == pb.STATE_LAUNCHING
    job = pb.read_push_job(work)
    assert job is not None and job["state"] == pb.STATE_LAUNCHING
    assert "pid" not in job and job["sha"] == _git(work, "rev-parse", "HEAD") and job["branch"] == BRANCH
    assert calls and calls[0][1] == pb.JOB_SCRIPT and calls[0][2] == ["--repo", str(work)]


def test_launch_inside_grace_is_in_flight_and_after_grace_relaunches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, _ = _build(tmp_path, remote_sleep=0)
    calls: list = []
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: calls.append(a) or True)
    assert pb.launch_push_job(work) == pb.STATE_LAUNCHING
    assert pb.launch_push_job(work) == pb.LAUNCH_IN_FLIGHT
    assert len(calls) == 1
    job = pb.read_push_job(work)
    job["launched_at"] = time.time() - pb.PUSH_JOB_LAUNCH_GRACE_SECS - 5
    pb._write_job(work, job)
    assert pb.launch_push_job(work) == pb.STATE_LAUNCHING
    assert len(calls) == 2


def test_launch_with_live_running_pid_spawns_no_second_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, _ = _build(tmp_path, remote_sleep=0)
    calls: list = []
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: calls.append(a) or True)
    import os

    pb._write_job(
        work, {"state": pb.STATE_RUNNING, "pid": os.getpid(), "pid_start": pb._pid_start(os.getpid())}
    )
    assert pb.launch_push_job(work) == pb.LAUNCH_IN_FLIGHT
    assert calls == []


def test_launch_with_dead_running_pid_relaunches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, _ = _build(tmp_path, remote_sleep=0)
    calls: list = []
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: calls.append(a) or True)
    pb._write_job(work, {"state": pb.STATE_RUNNING, "pid": 2**22 + 12345, "pid_start": 1000.0})
    assert pb.launch_push_job(work) == pb.STATE_LAUNCHING
    assert len(calls) == 1


def test_spawn_failure_records_queued_and_returns_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, _ = _build(tmp_path, remote_sleep=0)
    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "spawn_detached", lambda *a, **k: False)
    assert pb.launch_push_job(work) == pb.LAUNCH_FAILED
    job = pb.read_push_job(work)
    assert job is not None and job["state"] == pb.STATE_QUEUED and job["last_stderr"] == "spawn failed"


def test_launch_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        raise OSError("job file unwritable")

    monkeypatch.setattr(pb, "_write_job", _boom)
    assert pb.launch_push_job("Z:/definitely/not/a/repo") == pb.LAUNCH_FAILED
