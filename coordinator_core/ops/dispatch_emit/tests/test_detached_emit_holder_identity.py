"""The detached emit waits on the submitting hook/client identity (pid + creation time), never a warm-pool worker pid."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import detached_emit, minted_run
from coordinator_core.session.core import warm_served_request
from coordinator_core.warm import entry_seam

RUN = "warp-holder-identity-20261217T000000-abc123"


@pytest.fixture
def sleeper():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.time() + 5
        while minted_run.process_birth(proc.pid) is None and time.time() < deadline:
            time.sleep(0.02)
        yield proc
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.deliberate_wall_clock(reason="the other process lives on; the child must leave at its first poll")
def test_a_live_pid_with_a_mismatched_birth_is_exited_within_one_poll(tmp_path, sleeper):
    started = time.monotonic()
    assert detached_emit._wait_for_hook_exit(tmp_path, RUN, sleeper.pid, 30.0, 0.05, hook_birth=1.0) == "exited"
    assert time.monotonic() - started < 1.0


def test_a_live_pid_with_the_matching_birth_still_waits_to_the_cap(tmp_path, sleeper):
    birth = minted_run.process_birth(sleeper.pid)
    assert detached_emit._wait_for_hook_exit(tmp_path, RUN, sleeper.pid, 0.2, 0.05, hook_birth=birth) == "timeout"


def test_no_recorded_birth_keeps_the_pid_only_wait(tmp_path, sleeper):
    assert detached_emit._wait_for_hook_exit(tmp_path, RUN, sleeper.pid, 0.2, 0.05) == "timeout"


def test_a_falsy_hook_pid_is_exited(tmp_path):
    assert detached_emit._wait_for_hook_exit(tmp_path, RUN, 0, 5.0, 0.05) == "exited"


def test_main_accepts_a_fifth_birth_argv_and_four_argv_still_works(tmp_path, monkeypatch):
    seen: list = []
    monkeypatch.setattr(detached_emit, "capture_stderr", lambda *a: None)
    monkeypatch.setattr(detached_emit, "install_exit_recorders", lambda *a: None)
    monkeypatch.setattr(detached_emit, "run", lambda root, run_id, pid, params, **kw: seen.append((pid, kw)) or 0)
    params = str(tmp_path / "p.json")
    assert detached_emit.main([str(tmp_path), RUN, "7", params, "12.5"]) == 0
    assert detached_emit.main([str(tmp_path), RUN, "7", params, ""]) == 0
    assert detached_emit.main([str(tmp_path), RUN, "7", params]) == 0
    assert [kw["hook_birth"] for _, kw in seen] == [12.5, None, None]
    assert detached_emit.main([str(tmp_path), RUN, "7"]) == 2


def test_outside_a_warm_request_the_identity_is_this_process():
    pid, birth = detached_emit.hook_holder_identity()
    assert pid == os.getpid() and birth == minted_run.process_birth(os.getpid())


def test_warm_served_isolated_identity_is_the_carried_caller_pid_not_the_worker(sleeper):
    with warm_served_request(True), entry_seam._environ_identity_borrow({}, True, str(sleeper.pid)):
        pid, birth = detached_emit.hook_holder_identity()
    assert pid == sleeper.pid and pid != os.getpid()
    assert birth == minted_run.process_birth(sleeper.pid)
    assert entry_seam.isolated_caller_pid() is None


def test_warm_served_without_a_carried_caller_pid_has_no_identity(monkeypatch):
    monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    with warm_served_request(True), entry_seam._environ_identity_borrow({}, True, None):
        assert detached_emit.hook_holder_identity() == (None, None)


def test_a_non_isolated_warm_dispatch_never_trusts_an_inherited_claude_pid(monkeypatch):
    monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    with warm_served_request(True), entry_seam._environ_identity_borrow({}, False, None):
        assert detached_emit.hook_holder_identity() == (None, None)


def test_a_dead_carried_caller_pid_has_no_identity(monkeypatch):
    from coordinator_core.group_em import session_registry

    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)
    with warm_served_request(True), entry_seam._environ_identity_borrow({}, True, "999999"):
        assert detached_emit.hook_holder_identity() == (None, None)


@pytest.mark.deliberate_wall_clock(reason="the other process lives on; the child must not wait out its cap")
def test_the_child_script_exits_fast_for_a_live_pid_with_a_mismatched_birth(tmp_path, sleeper):
    (tmp_path / ".git").mkdir()
    params = tmp_path / "p.json"
    params.write_text("{}", encoding="utf-8")
    script = Path(detached_emit.__file__)
    env = {**os.environ, "PYTHONPATH": str(script.parents[3])}
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, str(script), str(tmp_path), RUN, str(sleeper.pid), str(params), "1.0"],
        env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert time.monotonic() - started < 30
    assert "still held the emit after" not in (done.stdout + done.stderr)
    log = tmp_path / "state" / "housekeeping-failures.log"
    assert not log.exists() or "still held the emit after" not in log.read_text(encoding="utf-8")
