"""An owner withdraws its own minted entry on a halted, fireless run even while the owner is live."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops import ask_spool_withdraw as op
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_STAGE_FILE
from coordinator_core.warm import live_runs

OWNER = "owner-sess"
OTHER = "other-sess"
RUN = "ask-20261215T161427-e1809e"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)


def _minted(root: Path, *, stage_owner: str = OWNER) -> str:
    sid, _ = record.spool_ask(str(root), b'{"a":1}', session_id=OWNER, tool_use_id="tu", reason="engine_unreachable")
    path = record.claim(str(root), sid)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "run_id": RUN, "minted_here": True}, payload)
    record.mark_minted(str(root), sid)
    rd = root / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "halted.json").write_text(
        json.dumps({"status": "resumed", "halted": "criterion_not_met"}), encoding="utf-8")
    (rd / RUN_STAGE_FILE).write_text(
        json.dumps({"stage": "staged", "session_id": stage_owner}), encoding="utf-8")
    return sid


def _call(root: Path, sid: str, caller: str, monkeypatch) -> dict:
    monkeypatch.setattr("coordinator_core.group_em.read_pass.caller_session_id", lambda: caller)
    return op._handler({"spool_id": sid, "reason": "r", "repo_root": str(root)}, None)


def test_live_owner_withdraws_own_minted_entry(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: True)
    sid = _minted(tmp_path)
    out = _call(tmp_path, sid, OWNER, monkeypatch)
    assert out == {"spool_id": sid, "state": "withdrawn", "withdrawn": True}
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))
    assert header["withdrawn_by"] == "owner"


def test_foreign_caller_stays_minted(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: True)
    sid = _minted(tmp_path)
    out = _call(tmp_path, sid, OTHER, monkeypatch)
    assert (out["state"], out["withdrawn"]) == ("minted", False)


def test_live_fire_stays_minted_for_the_owner(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    sid = _minted(tmp_path)
    out = _call(tmp_path, sid, OWNER, monkeypatch)
    assert (out["state"], out["withdrawn"]) == ("minted", False)


def test_another_live_stage_owner_still_holds_the_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: True)
    sid = _minted(tmp_path, stage_owner=OTHER)
    out = _call(tmp_path, sid, OWNER, monkeypatch)
    assert (out["state"], out["withdrawn"]) == ("minted", False)
