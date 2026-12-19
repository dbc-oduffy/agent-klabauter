"""A queued refire retires as started only on proof a driver started its run after the entry's `minted_at`; otherwise its owner gets the start call once."""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone

import pytest

from coordinator_core.ask_spool import drain, notice, record
from coordinator_core.ask_spool.tests.test_drain_held import _isolated, _read, gate  # noqa: F401 - fixtures and helpers
from coordinator_core.ops.dispatch_emit import halted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, RUN_STAGE_FILE, record_dir

SESSION = "sess-queued"
RUN = "warp-2026-12-19-x-aaaaaa-20261219T113857-cf26fc"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stage(root, stage: str, at: float) -> None:
    path = record_dir(root, RUN) / RUN_STAGE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"stage": stage, "last_activity_at": _iso(at)}), encoding="utf-8")


def _queued_entry(root, minted_at: float):
    """A queued minted entry for a resumed run whose `run-stage.json` still holds a stage from before its halt."""
    sid = "c" * 16
    script = root / RUN_DIR_ROOT / f"{RUN}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(b"// queued refire")
    header = {
        "spool_id": sid, "session_id": SESSION, "spooled_at": 1.0, "minted_at": minted_at, "minted_here": True, "queued": True,
        "run_id": RUN, "script_path": str(script), "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
    }
    payload = json.dumps({"tool_name": "Workflow", "session_id": SESSION, "tool_use_id": "tu", "tool_input": {"name": "ask", "args": "x"}}).encode()
    path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    drain._rewrite(path, header, payload)
    drain._owe_fire(str(root), sid, 0.0)
    return sid, script


@pytest.fixture
def fires(monkeypatch):
    calls: list = []
    monkeypatch.setattr(drain, "_default_fire", lambda root, run_id: calls.append(run_id) or {"fire_id": "d", "state": "running"})
    return calls


def _drain(root, fires, now=None):
    return drain.run(str(root), now=now, fire=lambda r, run_id: fires.append(run_id) or {"fire_id": "d", "state": "running"})


def _proof_fire(monkeypatch, tmp_path, at: float):
    rec = {"run_id": RUN, "fire_id": "f1", "reserved_at": at, "state": "running"}
    monkeypatch.setattr(halted_run, "_fire_records", lambda root: [rec])


def _proof_token(monkeypatch, tmp_path, at: float):
    receipt = tmp_path / "receipt.json"
    receipt.write_text("{}", encoding="utf-8")
    os.utime(receipt, (at, at))
    monkeypatch.setattr(run_token, "_record_path", lambda root, run_id, **kind: receipt if kind.get("retired") else None)


def _proof_stage(monkeypatch, tmp_path, at: float):
    _stage(tmp_path, "staged", at)


PROOFS = {"fire id": _proof_fire, "consumed token": _proof_token, "stage change": _proof_stage}


def test_a_run_staged_before_the_mint_is_not_retired_and_its_owner_gets_the_start_call_once(tmp_path, gate, fires):
    minted = time.time() - 60
    sid, script = _queued_entry(tmp_path, minted)
    _stage(tmp_path, "staged", minted - 3600)
    now = time.time()
    _drain(tmp_path, fires, now)
    _drain(tmp_path, fires, now + 400)
    entry = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert "recovery_retired" not in entry and entry["start_noticed_at"] and fires == []
    text = notice.advisory_text(str(tmp_path), SESSION)
    assert text.count("Workflow({scriptPath: ") == 1 and script.as_posix() in text
    assert "nothing to start" not in text and "already at stage" not in text


@pytest.mark.parametrize("name", list(PROOFS))
def test_each_proof_dated_after_the_mint_retires_the_entry_with_no_notice(tmp_path, gate, fires, monkeypatch, name):
    minted = time.time() - 60
    sid, _ = _queued_entry(tmp_path, minted)
    _stage(tmp_path, "staged", minted - 3600)
    PROOFS[name](monkeypatch, tmp_path, minted + 10)
    _drain(tmp_path, fires)
    entry = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert entry["recovery_retired"].startswith(f"run {RUN} already at stage")
    assert notice.advisory_text(str(tmp_path), SESSION) == "" and fires == []


@pytest.mark.parametrize("name", list(PROOFS))
def test_the_same_proof_dated_before_the_mint_does_not_retire_it(tmp_path, gate, fires, monkeypatch, name):
    minted = time.time() - 60
    sid, _ = _queued_entry(tmp_path, minted)
    _stage(tmp_path, "staged", minted - 3600)
    PROOFS[name](monkeypatch, tmp_path, minted - 30)
    _drain(tmp_path, fires)
    assert "recovery_retired" not in _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert "Workflow({scriptPath: " in notice.advisory_text(str(tmp_path), SESSION)


def test_the_stage_write_made_by_the_mint_itself_is_not_proof(tmp_path, gate, fires):
    minted = time.time() - 60
    sid, _ = _queued_entry(tmp_path, minted)
    _stage(tmp_path, "staged", minted + 1)
    _drain(tmp_path, fires)
    assert "recovery_retired" not in _read(tmp_path, sid, record.MINTED_SUFFIX)


def test_a_proof_that_cannot_be_read_or_dated_is_not_proof(tmp_path, gate, fires, monkeypatch):
    minted = time.time() - 60
    sid, _ = _queued_entry(tmp_path, minted)
    _stage(tmp_path, "staged", minted - 3600)
    monkeypatch.setattr(halted_run, "_fire_records", lambda root: True)
    undated = {"run_id": RUN, "fire_id": "f1", "state": "running"}
    assert drain._fire_started_since(tmp_path, RUN, minted) is False
    monkeypatch.setattr(halted_run, "_fire_records", lambda root: [undated])
    assert drain._fire_started_since(tmp_path, RUN, minted) is False
    path = record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX)
    header, _ = record.read_entry(path)
    assert drain._started_after_mint(tmp_path, RUN, {k: v for k, v in header.items() if k != "minted_at"}) is False


def test_a_notified_entry_retires_once_a_driver_starts_it_and_is_never_minted_again(tmp_path, gate, fires, monkeypatch):
    minted = time.time() - 60
    sid, _ = _queued_entry(tmp_path, minted)
    _stage(tmp_path, "staged", minted - 3600)
    now = time.time()
    _drain(tmp_path, fires, now)
    assert "start_noticed_at" in _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert notice.advisory_text(str(tmp_path), SESSION).count("Workflow(") == 1
    _stage(tmp_path, "staged", now + 20)
    _drain(tmp_path, fires, now + 400)
    assert "recovery_retired" in _read(tmp_path, sid, record.MINTED_SUFFIX)
    _drain(tmp_path, fires, now + 800)
    assert fires == [] and notice.advisory_text(str(tmp_path), SESSION) == ""
    assert record.list_pending(str(tmp_path)) == []
