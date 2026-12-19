"""A drain, an idle-tick sweep and a classify_tree call each list the record root once, minted_shells and minted_bound included."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, minted_bound, minted_shells, record
from coordinator_core.ask_spool.tests.test_drain import Engine, _spool
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import minted_run, run_pointers, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, write_run_stage
from coordinator_core.session import host_session_registry

LATE = drain.MINTED_DISPATCH_DEADLINE_SECONDS + 60


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid, directory=None: False)
    monkeypatch.setattr(host_session_registry, "terminal_receipt_dead", lambda sid, directory=None, **kw: False)
    minted_bound._LAST_TICK.clear()


def _minted(root: Path) -> str:
    sid = _spool(root)
    drain.run(str(root), evaluate=Engine(root))
    header, _ = record.read_entry(record.entry_path(str(root), sid, record.MINTED_SUFFIX))
    write_run_stage(root, header["run_id"], "minted")
    return header["run_id"]


def _count(monkeypatch, root: Path) -> dict:
    target = os.path.normpath(root / RECORD_DIR_ROOT)
    count = {"n": 0}
    real = os.scandir

    def counting(path="."):
        if isinstance(path, (str, os.PathLike)) and os.path.normpath(os.fspath(path)) == target:
            count["n"] += 1
        return real(path)

    monkeypatch.setattr(os, "scandir", counting)
    return count


def test_idle_tick_sweeps_list_the_record_root_once(tmp_path, monkeypatch):
    _minted(tmp_path)
    count = _count(monkeypatch, tmp_path)
    minted_bound._run_sweeps(str(tmp_path), time.time() + LATE)
    assert count["n"] == 1


def test_classify_tree_lists_the_record_root_once(tmp_path, monkeypatch):
    _minted(tmp_path)
    count = _count(monkeypatch, tmp_path)
    minted_bound.classify_tree(tmp_path, time.time() + LATE)
    assert count["n"] == 1


def test_classify_tree_with_blocker_waiters_shares_the_listing_with_shells(tmp_path, monkeypatch):
    _minted(tmp_path)
    count = _count(monkeypatch, tmp_path)
    monkeypatch.setattr(minted_bound, "_classify_tree", lambda *a, **k: [])
    monkeypatch.setattr(minted_bound, "_minted_blocker_waiters", lambda root, now: minted_shells.shells(root, now=now) and [])
    minted_bound.classify_tree(tmp_path, time.time() + LATE)
    assert count["n"] == 1


def test_a_drain_lists_the_record_root_once(tmp_path, monkeypatch):
    _minted(tmp_path)
    count = _count(monkeypatch, tmp_path)
    drain.run(str(tmp_path), now=time.time() + LATE)
    assert count["n"] == 1


def test_shells_inside_an_open_block_read_the_shared_listing_and_outside_it_list_afresh(tmp_path, monkeypatch):
    _minted(tmp_path)
    count = _count(monkeypatch, tmp_path)
    with wrd.one_listing_per_sweep():
        first = minted_shells.shells(tmp_path)
        second = minted_shells.shells(tmp_path)
    assert first == second
    assert count["n"] == 1
    minted_shells.shells(tmp_path)
    assert count["n"] == 2


def test_a_drain_reconciles_the_pointers_once(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(run_pointers, "reconcile", lambda root, lister: calls.append(lister) or True)
    drain.run(str(tmp_path), now=time.time())
    assert calls == [run_token._pointer_lister]


def _legacy_marker(root: Path, run_id: str) -> Path:
    path = root / RECORD_DIR_ROOT / run_id / minted_run.DEFERRED_MARKER
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    return path


def test_legacy_deferred_markers_move_once_per_checkout(tmp_path):
    first = _legacy_marker(tmp_path, "ask-20261201T100000-aaaaaa")
    home = minted_run._deferred_dir(tmp_path)
    if home is None:
        pytest.skip("no engine record dir in this fixture")
    drain.run(str(tmp_path), now=time.time())
    assert not first.exists() and (home / "ask-20261201T100000-aaaaaa.json").is_file()
    assert (home / drain._LEGACY_ADOPTED_MARK).is_file()
    later = _legacy_marker(tmp_path, "ask-20261201T100001-bbbbbb")
    drain.run(str(tmp_path), now=time.time())
    assert later.exists()


def test_a_second_checkout_is_not_skipped_by_the_first_checkouts_record(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    marker = _legacy_marker(other, "ask-20261201T100002-cccccc")
    home = minted_run._deferred_dir(other)
    if home is None:
        pytest.skip("no engine record dir in this fixture")
    drain.run(str(tmp_path / "unrelated"), now=time.time())
    drain.run(str(other), now=time.time())
    assert not marker.exists()
