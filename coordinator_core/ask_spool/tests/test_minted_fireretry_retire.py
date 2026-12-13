"""A minted entry whose run cannot fire is retired by its owner; a retry never starts a second chain."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

OWNER = "owner-sess"
RUN = "ask-20261213T191934-a6816f"
CHILD = "warp-2026-12-14-child-aaaaaa"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _minted(root: Path, *, session=OWNER, halted=True, fireretry=True, **extra) -> str:
    sid, _ = record.spool_ask(str(root), b'{"a":1}', session_id=session, tool_use_id="tu", reason="engine_unreachable")
    path = record.claim(str(root), sid)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "run_id": RUN, "minted_here": True, **extra}, payload)
    minted = record.mark_minted(str(root), sid)
    rd = root / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True, exist_ok=True)
    if halted:
        (rd / "halted.json").write_text(
            json.dumps({"status": "resumed", "halted": "refusal engine-fire-refused"}), encoding="utf-8")
    if fireretry:
        drain._owe_fire(str(root), sid, 1.0)
    assert os.path.exists(minted)
    return sid


def _retry(root: Path, sid: str) -> str:
    return record.entry_path(str(root), sid, drain.FIRE_RETRY_SUFFIX)


def test_owner_retires_minted_entry_whose_run_is_halted(tmp_path: Path) -> None:
    sid = _minted(tmp_path)
    out = record.withdraw(str(tmp_path), sid, "cannot fire", caller_session=OWNER)
    assert out == {"spool_id": sid, "state": "withdrawn", "withdrawn": True}
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))
    assert (header["withdraw_reason"], header["withdrawn_by"]) == ("cannot fire", "owner")
    assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert not os.path.exists(_retry(tmp_path, sid))
    assert sid not in drain._owed_fires(str(tmp_path))


def test_foreign_caller_and_missing_caller_stay_refused(tmp_path: Path) -> None:
    sid = _minted(tmp_path)
    for caller in ("someone-else", None):
        out = record.withdraw(str(tmp_path), sid, "r", caller_session=caller)
        assert (out["state"], out["withdrawn"]) == ("minted", False)
    assert os.path.exists(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert os.path.exists(_retry(tmp_path, sid))


def test_run_without_halt_marker_stays_refused(tmp_path: Path) -> None:
    sid = _minted(tmp_path, halted=False)
    out = record.withdraw(str(tmp_path), sid, "r", caller_session=OWNER)
    assert (out["state"], out["withdrawn"]) == ("minted", False)


def test_live_run_stays_refused(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: True)
    sid = _minted(tmp_path)
    out = record.withdraw(str(tmp_path), sid, "r", caller_session=OWNER)
    assert (out["state"], out["withdrawn"]) == ("minted", False)


def test_fired_entry_stays_refused(tmp_path: Path) -> None:
    sid = _minted(tmp_path, fired="fire-1")
    out = record.withdraw(str(tmp_path), sid, "r", caller_session=OWNER)
    assert (out["state"], out["withdrawn"]) == ("minted", False)


def _child(root: Path) -> None:
    cd = root / RECORD_DIR_ROOT / CHILD
    cd.mkdir(parents=True, exist_ok=True)
    (cd / "run.json").write_text(json.dumps({"chain_parent": RUN}), encoding="utf-8")


def test_fireretry_with_a_chained_child_settles_instead_of_firing(tmp_path: Path) -> None:
    sid = _minted(tmp_path, fire_attempts=3)
    _child(tmp_path)
    calls = []
    drain._fire_minted(str(tmp_path), lambda root, run_id: calls.append(run_id) or {"fire_id": "f"}, 2.0)
    assert calls == []
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert CHILD in header["recovery_retired"]
    assert not os.path.exists(_retry(tmp_path, sid))


def test_fireretry_without_a_chained_child_is_not_settled(tmp_path: Path) -> None:
    sid = _minted(tmp_path, fire_attempts=3)
    drain._fire_minted(str(tmp_path), lambda root, run_id: {"fire_id": "f"}, 2.0)
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert "recovery_retired" not in header
