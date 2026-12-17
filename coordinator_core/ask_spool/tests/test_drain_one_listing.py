"""One drain lists each run-dir root (state/warp, scratch/warp) at most once across its minted sweeps, however many entries it holds."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ask_spool.tests.test_drain import Engine, _spool
from coordinator_core.ask_spool.tests.test_minted_without_dispatch_deadline import LATE, _marker, _minted_entry
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _count_listings(monkeypatch, root: Path) -> dict:
    watched = {os.path.normpath(root / RECORD_DIR_ROOT): 0, os.path.normpath(root / RUN_DIR_ROOT): 0}
    real = os.scandir

    def counting(path="."):
        if isinstance(path, (str, os.PathLike)):
            key = os.path.normpath(os.fspath(path))
            if key in watched:
                watched[key] += 1
        return real(path)

    monkeypatch.setattr(os, "scandir", counting)
    return watched


def test_a_drain_with_many_minted_entries_lists_each_run_root_once(tmp_path, monkeypatch):
    runs = []
    engine = Engine(tmp_path)
    for n in range(4):
        _spool(tmp_path, tuid=f"tu{n}")
    drain.run(str(tmp_path), evaluate=engine)
    from coordinator_core.ask_spool import record
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage

    for name in os.listdir(record.spool_dir(str(tmp_path))):
        if name.endswith(record.MINTED_SUFFIX):
            header, _ = record.read_entry(os.path.join(record.spool_dir(str(tmp_path)), name))
            write_run_stage(tmp_path, header["run_id"], "minted")
            runs.append(header["run_id"])
    assert len(runs) >= 3
    listings = _count_listings(monkeypatch, tmp_path)
    drain.run(str(tmp_path), now=time.time() + LATE)
    assert all(_marker(tmp_path, run_id)["halted"] == "minted_without_dispatch" for run_id in runs)
    assert max(listings.values()) <= 1, listings


def test_the_cache_does_not_outlive_the_drain(tmp_path, monkeypatch):
    _, run_id = _minted_entry(tmp_path)
    listings = _count_listings(monkeypatch, tmp_path)
    drain.run(str(tmp_path), now=time.time() + 10)
    first = dict(listings)
    drain.run(str(tmp_path), now=time.time() + 10)
    assert listings[os.path.normpath(tmp_path / RECORD_DIR_ROOT)] > first[os.path.normpath(tmp_path / RECORD_DIR_ROOT)]
    assert _marker(tmp_path, run_id) is None
