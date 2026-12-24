"""The long-op lane's overdue kill targets the claim's owning worker and that worker's own subtree only.

Two real long-op workers each hold a sleeping child. One control per test, each driven through a real
claim file and `_terminate_overdue_bounded`, the path an overdue long-op future takes.
"""

from __future__ import annotations

import concurrent.futures
import multiprocessing
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from coordinator_core.warm import dispatch_ack, server

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_SLEEP_CHILD = [sys.executable, "-c", "import time; time.sleep(120)"]


class _VersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


def _hold_with_child(claim_dir: str, key: str, marker: str) -> None:
    """Module-level so the spawned worker can unpickle it: take the claim, start a sleeping child, sleep."""
    claim = server._claim_path(claim_dir, key)
    assert claim is not None
    server._take_claim(claim, os.getpid())
    child = subprocess.Popen(_SLEEP_CHILD, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    Path(marker).write_text(f"{os.getpid()} {child.pid}", encoding="ascii")
    time.sleep(120)


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _gone(pid: int, secs: float = 10.0) -> bool:
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


class _Rig:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int) -> None:
        monkeypatch.setattr(server, "_ack_store", dispatch_ack.AckStore(boot_ns=0))
        monkeypatch.setattr(server, "_OVERDUE_REAP_GRACE_SECS", 600.0)
        self.claim_dir = tmp_path / "claims"
        self.claim_dir.mkdir()
        self.ctx = server._ServerContext(name="pipe-kill", sid="sid-kill", version_state=_VersionState(), engine_root=tmp_path)
        self.ctx._claim_dir = self.claim_dir
        self.dispatch_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        self.ctx._dispatch_pool = self.dispatch_pool
        self.pool = concurrent.futures.ProcessPoolExecutor(
            max_workers=workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=server._worker_process_init,
            initargs=(str(tmp_path / "stderr"),),
        )
        self.ctx._long_op_pool = self.pool
        self.futures: dict = {}
        self.pids: dict = {}
        self.extra: list = []
        self.tmp_path = tmp_path

    def hold(self, key: str) -> None:
        marker = self.tmp_path / f"{key}.pids"
        self.futures[key] = self.pool.submit(_hold_with_child, str(self.claim_dir), key, str(marker))
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline and not (marker.is_file() and marker.read_text(encoding="ascii").strip()):
            time.sleep(0.05)
        worker, child = (int(p) for p in marker.read_text(encoding="ascii").split())
        self.pids[key] = (worker, child)

    def overdue(self, key: str) -> bool:
        return self.ctx._terminate_overdue_bounded(self.pool, self.claim_dir / key, key, self.futures.get(key))

    def close(self) -> None:
        workers = [pid for pid, _child in self.pids.values()]
        workers += [p.pid for p in list((getattr(self.pool, "_processes", None) or {}).values())]
        victims = [child for _pid, child in self.pids.values()] + workers + self.extra
        for pid in victims:
            if not _alive(pid):
                continue
            try:
                psutil.Process(pid).kill()
            except Exception:  # noqa: BLE001 -- an orphan outside the test's tree is not ours to signal
                pass
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.dispatch_pool.shutdown(wait=True, cancel_futures=True)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    built: list = []

    def make(workers: int = 2) -> _Rig:
        made = _Rig(tmp_path, monkeypatch, workers)
        built.append(made)
        return made

    yield make
    for made in built:
        made.close()


def _two_held(rig) -> _Rig:
    made = rig(2)
    made.hold("k-owner")
    made.hold("k-other")
    assert made.pids["k-owner"][0] != made.pids["k-other"][0]
    return made


def _everything_alive(made: _Rig) -> bool:
    return all(_alive(pid) for pair in made.pids.values() for pid in pair)


@pytest.mark.parametrize("claim_state", ["absent", "not-a-pool-member"])
def test_a_missing_or_nonmember_claim_pid_targets_nothing_and_logs_a_typed_reason(
    rig, capsys: pytest.CaptureFixture, claim_state: str
) -> None:
    made = _two_held(rig)
    if claim_state == "not-a-pool-member":
        stranger = subprocess.Popen(_SLEEP_CHILD, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        made.extra.append(stranger.pid)
        (made.claim_dir / "k-stray").write_text(str(stranger.pid), encoding="ascii")
        key, reason = "k-stray", "claim-pid-not-member"
    else:
        key, reason = "k-never-claimed", "claim-pid-absent"
    capsys.readouterr()

    assert made.ctx._long_op_kill_target(made.pool, made.claim_dir / key) is None
    assert made.overdue(key) is False

    assert f"long-op-kill: no-target reason={reason}" in capsys.readouterr().err
    assert _everything_alive(made)
    assert made.ctx._long_op_pool is made.pool
    if claim_state == "not-a-pool-member":
        assert _alive(made.extra[0])


def test_a_claim_held_before_dispatch_with_no_worker_yet_targets_nothing(rig, capsys: pytest.CaptureFixture) -> None:
    made = _two_held(rig)
    claim = made.claim_dir / "k-queued"
    assert server._take_claim(claim, os.getpid(), on_error=False)
    capsys.readouterr()

    assert made.ctx._long_op_kill_target(made.pool, claim) is None
    assert made.overdue("k-queued") is False

    assert "long-op-kill: no-target reason=claim-pre-dispatch" in capsys.readouterr().err
    assert _everything_alive(made)
    assert made.ctx._long_op_pool is made.pool


def test_a_known_owning_worker_is_targeted_with_its_own_descendants_only(rig) -> None:
    made = _two_held(rig)
    owner_pid, owner_child = made.pids["k-owner"]

    pid, proc, descendants = made.ctx._long_op_kill_target(made.pool, made.claim_dir / "k-owner")
    assert (pid, proc.pid) == (owner_pid, owner_pid)
    assert descendants == [owner_child]

    made.overdue("k-owner")
    assert _gone(owner_child), "the owning worker's pytest child survived the overdue kill"
    assert made.ctx._long_op_pool is None, "the overdue long-op pool was not swapped out"
    assert made.ctx._dispatch_pool is made.dispatch_pool


def test_an_overdue_lone_worker_dies_with_its_child(rig) -> None:
    made = rig(1)
    made.hold("k-owner")
    owner_pid, owner_child = made.pids["k-owner"]

    made.overdue("k-owner")

    assert _gone(owner_child)
    assert _gone(owner_pid), "the owning worker was not killed with its child"


def test_an_unrelated_worker_and_its_descendants_are_preserved(rig) -> None:
    made = _two_held(rig)
    other_pid, other_child = made.pids["k-other"]
    _owner_pid, owner_child = made.pids["k-owner"]

    made.overdue("k-owner")
    assert _gone(owner_child)

    assert _alive(other_pid), "the unrelated long-op worker was killed"
    assert _alive(other_child), "the unrelated worker's child was killed"
    assert not made.futures["k-other"].done()
