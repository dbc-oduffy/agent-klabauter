"""`warm.request_status` says `worker_dead` for a claimed request whose worker process is gone.

Real child processes, killed; polled through a fresh CLI against the resident engine's store and
against the journal when no engine can be dialled.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

import coordinator_core.ops.warm_request_status as wrs
from coordinator_core.ops.tests.test_warm_request_status_resident import (  # noqa: F401 -- fixtures
    _fresh_cli_poll,
    resident_engine,
    runtime,
)
from coordinator_core.warm import breadcrumb, dispatch_ack, server
from coordinator_core.warm.engine_root import current_engine_clone

pytestmark = [pytest.mark.spawns_process]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class _EmptyPool:
    """A replaced pool: it no longer lists the claiming worker."""

    _processes: dict = {}


@pytest.fixture
def worker():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=_NO_WINDOW,
    )
    yield proc
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=10)


def _journal() -> str:
    return dispatch_ack.journal_dir_under(breadcrumb.svc_dir(current_engine_clone()))


def _claim(key: str, pid: int):
    claims = breadcrumb.svc_dir(current_engine_clone()) / server._CLAIMS_DIRNAME
    claims.mkdir(parents=True, exist_ok=True)
    path = claims / key
    path.write_text(str(pid), encoding="ascii")
    return path


def _kill_unreaped(proc) -> None:
    """Kill without reaping, so POSIX leaves a zombie; return once it has exited."""
    import psutil

    proc.kill()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if psutil.Process(proc.pid).status() == psutil.STATUS_ZOMBIE:
                return
        except psutil.NoSuchProcess:
            return
        time.sleep(0.02)
    raise AssertionError("killed worker never exited")


def _assert_worker_dead(answer: dict, pid: int) -> None:
    assert answer["state"] == dispatch_ack.STATE_UNKNOWABLE, answer
    assert answer["reason"] == dispatch_ack.REASON_WORKER_DEAD
    assert answer["worker_alive"] is False
    assert answer["worker_pid"] == pid


def _claimed_in_store(store, pid: int) -> str:
    store._journal_dir = _journal()
    key = dispatch_ack.mint_key()
    assert store.admit(key, "ceremony.commit_v2")
    store.bind_worker(key, server._worker_locator(_claim(key, pid), _EmptyPool()))
    return key


def _claimed_in_journal(pid: int) -> str:
    key = dispatch_ack.mint_key()
    assert dispatch_ack.record_pool_intent(_journal(), key, "ceremony.commit_v2")
    _claim(key, pid)
    return key


def test_store_reads_a_killed_worker_the_pool_no_longer_lists(resident_engine, runtime, tmp_path, worker):
    key = _claimed_in_store(resident_engine, worker.pid)
    assert _fresh_cli_poll(tmp_path, runtime, key)["state"] == dispatch_ack.STATE_EXECUTING

    _kill_unreaped(worker)

    _assert_worker_dead(_fresh_cli_poll(tmp_path, runtime, key), worker.pid)


def test_store_outcome_journaled_by_a_dead_worker_wins(resident_engine, runtime, tmp_path, worker):
    key = _claimed_in_store(resident_engine, worker.pid)
    _kill_unreaped(worker)
    assert dispatch_ack.record_outcome(_journal(), key, dispatch_ack.OUTCOME_RESULT, result={"ok": True})

    assert _fresh_cli_poll(tmp_path, runtime, key)["state"] == dispatch_ack.STATE_FINISHED


def test_journal_reads_a_killed_worker_under_a_live_engine(runtime, tmp_path, worker):
    key = _claimed_in_journal(worker.pid)
    assert _fresh_cli_poll(tmp_path, runtime, key)["state"] == dispatch_ack.STATE_EXECUTING

    _kill_unreaped(worker)

    _assert_worker_dead(_fresh_cli_poll(tmp_path, runtime, key), worker.pid)


def test_journal_outcome_written_between_reads_wins(runtime, worker, monkeypatch):
    key = _claimed_in_journal(worker.pid)
    real = dispatch_ack.claim_worker_gone

    def _lands_then_reads(*args, **kwargs):
        gone = real(*args, **kwargs)
        assert dispatch_ack.record_outcome(_journal(), key, dispatch_ack.OUTCOME_RESULT, result={"ok": True})
        return gone

    _kill_unreaped(worker)
    monkeypatch.setattr(dispatch_ack, "claim_worker_gone", _lands_then_reads)

    assert wrs._journaled_answer(key)["state"] == dispatch_ack.STATE_FINISHED


def test_journal_land_record_of_a_killed_worker_reads_worker_dead(runtime, tmp_path, worker):
    key = _claimed_in_journal(worker.pid)
    assert dispatch_ack.record_land_intent(_journal(), key, {"kind": "terminal_commit", "phase": "committing"})
    alive = _fresh_cli_poll(tmp_path, runtime, key)
    assert alive["reason"] == "no-resident-engine", alive

    _kill_unreaped(worker)

    answer = _fresh_cli_poll(tmp_path, runtime, key)
    _assert_worker_dead(answer, worker.pid)
    assert answer["land_record"] == {"verdict": dispatch_ack.LAND_VERDICT_UNRESOLVED, "phase": "committing"}


def test_journal_safe_commit_record_keeps_its_own_answer(runtime, worker):
    key = _claimed_in_journal(worker.pid)
    record = {"kind": dispatch_ack.LAND_KIND_SAFE_COMMIT, "phase": "committing"}
    assert dispatch_ack.record_land_intent(_journal(), key, record)
    _kill_unreaped(worker)

    answer = wrs._journaled_answer(key)

    assert answer["reason"] == "no-resident-engine"
    assert answer["land_record"]["retry"]["eligible"] is False


def test_journal_unclaimed_and_withdrawn_requests_still_read_executing(runtime):
    unclaimed = dispatch_ack.mint_key()
    assert dispatch_ack.record_pool_intent(_journal(), unclaimed, "ceremony.commit_v2")
    withdrawn = _claimed_in_journal(os.getpid())  # the claim names the intent's own engine

    for key in (unclaimed, withdrawn):
        assert wrs._journaled_answer(key)["state"] == dispatch_ack.STATE_EXECUTING


def test_a_claim_older_than_its_pids_process_reads_dead(runtime, worker):
    key = _claimed_in_journal(worker.pid)
    claim = breadcrumb.svc_dir(current_engine_clone()) / server._CLAIMS_DIRNAME / key
    hour_ago = time.time() - 3600
    os.utime(claim, (hour_ago, hour_ago))

    _assert_worker_dead(wrs._journaled_answer(key), worker.pid)


def test_live_worker_of_a_gone_engine_still_reads_executing(runtime, worker, monkeypatch):
    key = _claimed_in_journal(worker.pid)
    monkeypatch.setattr(dispatch_ack, "_intent_owner_alive", lambda intent: False)
    monkeypatch.setattr(dispatch_ack, "reconcile_intent", lambda *a, **k: None)

    assert wrs._journaled_answer(key)["state"] == dispatch_ack.STATE_EXECUTING


def test_gone_engine_with_no_recordable_resolution_reads_worker_dead(runtime, monkeypatch):
    key = dispatch_ack.mint_key()
    assert dispatch_ack.record_pool_intent(_journal(), key, "ceremony.commit_v2")
    monkeypatch.setattr(dispatch_ack, "_intent_owner_alive", lambda intent: False)
    monkeypatch.setattr(dispatch_ack, "reconcile_intent", lambda *a, **k: None)

    answer = wrs._journaled_answer(key)

    assert (answer["state"], answer["reason"]) == (dispatch_ack.STATE_UNKNOWABLE, dispatch_ack.REASON_WORKER_DEAD)


def test_unreadable_liveness_counts_as_alive(monkeypatch, worker):
    import psutil

    def _denied(*_a, **_k):
        raise psutil.AccessDenied()

    with monkeypatch.context() as patched:  # undone before the fixture kills the worker
        patched.setattr(psutil, "Process", _denied)
        assert dispatch_ack.pid_alive(worker.pid, started_by=0.0) is True
