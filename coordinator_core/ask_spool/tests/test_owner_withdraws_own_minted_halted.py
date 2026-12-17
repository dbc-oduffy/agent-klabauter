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


RETRY = "pipeline-research-20261217T223901-91242f"

def _recovery_minted(root: Path, *, with_record: bool = False) -> str:
    sid, _ = record.spool_ask(str(root), b'{"a":2}', session_id="pending-oracle", tool_use_id="tu2", reason="unlanded-ask")
    path = record.claim(str(root), sid)
    header, payload = record.read_entry(path)
    witness = {"kind": "run_ended", "ref": RUN}
    drain._rewrite(path, {**header, "run_id": RETRY, "recovery_minted_run": RETRY, "minted_here": True,
                          "recovery_event": {"clearing_witness": witness}}, payload)
    record.mark_minted(str(root), sid)
    rd = root / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True, exist_ok=True)
    (rd / RUN_STAGE_FILE).write_text(json.dumps({"stage": "halted", "session_id": OWNER}), encoding="utf-8")
    scratch = root / "scratch" / "warp" / RETRY
    scratch.mkdir(parents=True)
    (scratch / "ask.md").write_text("audit", encoding="utf-8")
    (scratch / "submission.json").write_text("{}", encoding="utf-8")
    if with_record:
        (scratch / RUN_STAGE_FILE).write_text(json.dumps({"stage": "staged", "session_id": OWNER}), encoding="utf-8")
    return sid




def test_the_retried_runs_owner_withdraws_an_unrecorded_recovery_retry(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: True)
    sid = _recovery_minted(tmp_path)
    assert _call(tmp_path, sid, OTHER, monkeypatch)["withdrawn"] is False
    assert _call(tmp_path, sid, OWNER, monkeypatch) == {"spool_id": sid, "state": "withdrawn", "withdrawn": True}


def test_a_started_recovery_retry_still_needs_a_halt(tmp_path: Path, monkeypatch) -> None:
    sid = _recovery_minted(tmp_path, with_record=True)
    assert (_call(tmp_path, sid, OWNER, monkeypatch)["state"]) == "minted"
