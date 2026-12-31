"""walk_leg.lease: exclusion, dead-holder reaping, reap race, two-process serialization."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from coordinator_core.walk_leg.contract import WalkLeaseLike
from coordinator_core.walk_leg.lease import WalkLease, WalkLeaseBusy, lease_path


class _Procs:
    """Fake process table: `live` maps pid -> ctime."""

    def __init__(self, live=None, me=(100, 5)):
        self.live = dict(live or {})
        self.me = me
        self.live[me[0]] = me[1]

    def alive(self, pid, ctime):
        return self.live.get(pid) == ctime

    def creation_time(self, pid):
        return self.live.get(pid)


def _write(path: Path, pid, ctime, run="r", row="C"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "creation_time": ctime, "run": run, "row": row}))


def _lease(tmp_path, procs=None, **kw):
    return WalkLease("runA", "C1", path=tmp_path / "box.lease", procs=procs or _Procs(), pid=100, poll_interval=0.01, **kw)


def test_is_walk_lease_like(tmp_path):
    assert isinstance(_lease(tmp_path), WalkLeaseLike)


def test_acquire_writes_record_and_release_removes(tmp_path):
    lease = _lease(tmp_path)
    assert lease.acquire(1) is True
    rec = json.loads((tmp_path / "box.lease").read_text())
    assert rec == {"pid": 100, "creation_time": 5, "run": "runA", "row": "C1"}
    lease.release()
    assert not (tmp_path / "box.lease").exists()


def test_live_holder_blocks_and_busy_names_run_and_row(tmp_path):
    procs = _Procs({200: 7})
    _write(tmp_path / "box.lease", 200, 7, run="other-run", row="CLICK9")
    with pytest.raises(WalkLeaseBusy) as ei:
        _lease(tmp_path, procs).acquire(0.05)
    assert "other-run" in str(ei.value) and "CLICK9" in str(ei.value)
    assert (tmp_path / "box.lease").exists()


def test_dead_holder_is_reaped(tmp_path):
    _write(tmp_path / "box.lease", 200, 7)
    lease = _lease(tmp_path, _Procs())
    assert lease.acquire(1) is True
    assert json.loads((tmp_path / "box.lease").read_text())["pid"] == 100


def test_reused_pid_with_new_ctime_reads_dead(tmp_path):
    _write(tmp_path / "box.lease", 200, 7)
    assert _lease(tmp_path, _Procs({200: 999})).acquire(1) is True


def test_release_leaves_a_lease_that_is_not_ours(tmp_path):
    lease = _lease(tmp_path)
    lease.acquire(1)
    _write(tmp_path / "box.lease", 300, 9)
    lease.release()
    assert (tmp_path / "box.lease").exists()


def test_context_manager(tmp_path):
    with _lease(tmp_path):
        assert (tmp_path / "box.lease").exists()
    assert not (tmp_path / "box.lease").exists()


def test_reaper_never_unlinks_a_live_holders_fresh_lease(tmp_path):
    """A reaper that displaced a live holder's lease puts it back."""
    path = tmp_path / "box.lease"
    procs = _Procs({200: 7})
    reaper = _lease(tmp_path, procs)
    _write(path, 300, 9)  # dead record the reaper saw
    real = reaper._holder_dead
    calls = {"n": 0}

    def swapped(rec):
        calls["n"] += 1
        if calls["n"] == 1:
            return True
        return real(rec)

    reaper._holder_dead = swapped
    _write(path, 200, 7)  # live holder created its lease after the reaper's first read
    reaper._reap()
    assert json.loads(path.read_text())["pid"] == 200
    assert not list(tmp_path.glob("box.lease.tomb.*"))


def test_two_reapers_on_one_dead_record_leave_exactly_one_holder(tmp_path):
    path = tmp_path / "box.lease"
    _write(path, 300, 9)
    results, errors = [], []
    procs = _Procs({100: 5, 101: 6})

    def run(pid):
        try:
            lease = WalkLease(f"r{pid}", "C1", path=path, procs=procs, pid=pid, poll_interval=0.005)
            lease.acquire(0.3)
            results.append(pid)
        except WalkLeaseBusy:
            results.append(None)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(p,)) for p in (100, 101)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert json.loads(path.read_text())["pid"] == winners[0]


def test_default_path_is_under_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    assert lease_path() == tmp_path / "walk-leg" / "box.lease"


_CHILD = """
import sys, time
from coordinator_core.walk_leg.lease import WalkLease
log = sys.argv[1]
with WalkLease(sys.argv[2], "C1", poll_interval=0.01):
    with open(log, "a") as fh:
        fh.write("in %r\\n" % time.time())
    time.sleep(0.4)
    with open(log, "a") as fh:
        fh.write("out %r\\n" % time.time())
"""


def test_two_processes_hold_intervals_do_not_overlap(tmp_path):
    import os

    repo = Path(__file__).resolve().parents[3]
    env = dict(os.environ, COORDINATOR_SETTINGS_HOME=str(tmp_path / "home"), PYTHONPATH=str(repo))
    logs = [tmp_path / "log0", tmp_path / "log1"]
    procs = [
        subprocess.Popen([sys.executable, "-c", _CHILD, str(log), f"run{i}"], env=env, cwd=repo, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for i, log in enumerate(logs)
    ]
    for p in procs:
        assert p.wait(timeout=60) == 0
    spans = []
    for log in logs:
        lines = log.read_text().splitlines()
        assert [ln.split()[0] for ln in lines] == ["in", "out"]
        spans.append((float(lines[0].split()[1]), float(lines[1].split()[1])))
    spans.sort()
    assert spans[0][1] <= spans[1][0]


def test_unreadable_creation_time_holder_alive_is_not_reaped(tmp_path, monkeypatch):
    import os

    from coordinator_core.walk_leg import lease as lease_mod

    _write(tmp_path / "box.lease", os.getpid(), 0, run="other", row="C9")
    with pytest.raises(WalkLeaseBusy):
        _lease(tmp_path).acquire(0.05)
    assert (tmp_path / "box.lease").exists()
    monkeypatch.setattr(lease_mod, "_pid_exists", lambda pid: False)
    assert _lease(tmp_path).acquire(1) is True
