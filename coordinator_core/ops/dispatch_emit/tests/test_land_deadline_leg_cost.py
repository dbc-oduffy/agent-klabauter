"""land_deadline.leg_costs() entries carry the worktree bytes each leg read."""

from __future__ import annotations

import subprocess
import time

import pytest

from coordinator_core.git import call_io_scope, commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_withheld_index, land_deadline, land_run, run_lineage
from coordinator_core.telemetry import spawn_counter

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _read(root, rel: str, size: int) -> None:
    (root / rel).write_bytes(b"x" * size)
    assert commit.checkin_blob_sha(root, rel) is not None


def test_each_leg_reports_only_its_own_bytes(tmp_path):
    with land_deadline.scope(budget_secs=None):
        _read(tmp_path, "a.txt", 100)
        land_deadline.check("land_run.dirty_scan")
        _read(tmp_path, "b.txt", 30)
        _read(tmp_path, "c.txt", 12)
        land_deadline.check("land_run.next")
        costs = land_deadline.leg_costs()
    by_leg = {c["leg"]: c for c in costs}
    assert by_leg[land_deadline.SCOPE_LEG]["bytes_read"] == 100
    assert by_leg["land_run.dirty_scan"]["bytes_read"] == 42
    assert by_leg["land_run.next"]["bytes_read"] == 0
    assert all("bytes_read" in c and "spawns" in c for c in costs)


def test_a_halt_carries_bytes_read(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(land_deadline, "_now", lambda: clock[0])
    with land_deadline.scope(budget_secs=1.0):
        land_deadline.check("land_run.dirty_scan")
        _read(tmp_path, "a.txt", 64)
        clock[0] = 99.0
        with pytest.raises(land_deadline.LandDeadlineExceeded) as exc:
            land_deadline.check("land_run.later")
    dirty = next(e for e in exc.value.legs if e["leg"] == "land_run.dirty_scan")
    assert dirty["bytes_read"] == 64


def test_leg_costs_is_empty_outside_a_scope_and_the_counter_unbinds(tmp_path):
    assert land_deadline.leg_costs() == []
    with land_deadline.scope(budget_secs=None):
        pass
    assert commit.bytes_read_total() == 0
    (tmp_path / "z.txt").write_bytes(b"zzz")
    commit.checkin_blob_sha(tmp_path, "z.txt")
    assert commit.bytes_read_total() == 0


def test_a_nested_scope_shares_the_outer_counter(tmp_path):
    with land_deadline.scope(budget_secs=None):
        _read(tmp_path, "a.txt", 10)
        with land_deadline.scope(budget_secs=None):
            _read(tmp_path, "b.txt", 5)
        assert commit.bytes_read_total() == 15


_PATHS = 200
_PEERS = 200


def _git(root, *args):
    git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, creationflags=_NO_WINDOW,
    )


def test_halted_landing_peer_hunk_scan_reads_per_landing_state_once(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    (tmp_path / "seed.txt").write_bytes(b"seed\n")
    _git(tmp_path, "add", "seed.txt")
    _git(tmp_path, "commit", "-q", "-m", "base")
    own = "state/warp/run-own"
    (tmp_path / own).mkdir(parents=True)
    withheld = {f"pkg/mod{i}.py": "dirt" for i in range(_PATHS)}
    for rel in withheld:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"x\n")
    for n in range(_PEERS):
        halted_withheld_index.add_run(tmp_path, f"warp-peer{n}-20261201T00000{n % 10}-aaaaaa", list(withheld), declared=list(withheld))

    halted_withheld_index.entries(tmp_path)
    reads = {"entries": 0, "kin": 0}
    entries, chain_kin = halted_withheld_index.entries, run_lineage.chain_kin

    def counted_entries(*a, **k):
        reads["entries"] += 1
        return entries(*a, **k)

    def counted_kin(*a, **k):
        reads["kin"] += 1
        return chain_kin(*a, **k)

    monkeypatch.setattr(halted_withheld_index, "entries", counted_entries)
    monkeypatch.setattr(run_lineage, "chain_kin", counted_kin)
    reply = {"committed": True, "withheld": withheld, "record_dir": own}

    with call_io_scope.call_io_scope(), land_deadline.scope(budget_secs=None):
        spawns0 = spawn_counter.scope_spawns()
        cpu0 = time.process_time()
        land_run._stamp_withheld_prints(tmp_path, reply)
        cpu_ms = (time.process_time() - cpu0) * 1000
        spawns = spawn_counter.scope_spawns() - spawns0

    assert len((tmp_path / own / "withheld-prints.json").read_text(encoding="utf-8")) > 0
    assert reads["entries"] == 1
    assert reads["kin"] == 1
    assert spawns == 0
    assert cpu_ms < 500
