"""A queued owner-loss recovery whose minted child has no run dir is recomposed, or withdrawn with a named reason on the first drain."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PREDECESSOR = "ask-20261104T090000-bbbbbb"
_SIZING = "state/sizings/2026-12/2026-12-03-x.yaml"
_OWNER = "sess-owner"
_STEP = 7 * 24 * 3600.0


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _recovery_entry(tmp_path, monkeypatch, source="pending-oracle"):
    from coordinator_core.ops.dispatch_emit import blocker_check, pending_oracle, run_token

    root = write_checkout_head(tmp_path.resolve())
    shelved = root / "archive" / "sizings" / "2026-12" / "2026-12-03-x.yaml"
    shelved.parent.mkdir(parents=True)
    shelved.write_text("deliverable_id: delivery\n", encoding="utf-8")
    monkeypatch.setattr(blocker_check, "evaluate", lambda r, b: blocker_check.Verdict(blocker_check.CLEARED, {"sha": "a" * 40}))
    monkeypatch.setattr(run_token, "_read_rec", lambda r, run_id, **kw: {"run_id": run_id, "session_id": _OWNER})
    event = {"repo": str(root), "delivery_id": "delivery",
             "clearing_witness": {"kind": "run_landed", "ref": _PREDECESSOR, "sha": "a" * 40}}
    assert pending_oracle.spool_refire(root, _PREDECESSOR, _SIZING, 5, prior=4, recovery_event=event, source=source)
    (sid,) = [n[: -len(record.PENDING_SUFFIX)] for n in os.listdir(record.spool_dir(str(root))) if n.endswith(record.PENDING_SUFFIX)]
    return root, sid


def _engine(root, calls, *, dir_from_call=None):
    """An engine that names the child run each call; its run dir appears from call number `dir_from_call` on, never when None."""

    def evaluate(payload):
        calls.append(payload)
        if dir_from_call is not None and len(calls) >= dir_from_call:
            (root / RUN_DIR_ROOT / _PREDECESSOR).mkdir(parents=True, exist_ok=True)
        return {"hookSpecificOutput": {
            "permissionDecision": "allow",
            "updatedInput": {"scriptPath": "x"},
            "permissionDecisionReason": f"Submitted to the engine as run {_PREDECESSOR}.",
        }}

    return evaluate


def _notices(root, session):
    path = root / ".coordinator-local" / "ask-spool" / "notices" / f"{session}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _state(root, sid, suffix):
    return os.path.exists(record.entry_path(str(root), sid, suffix))


def _assert_withdrawn_once(root, sid, counts):
    assert counts["withdrawn"] == 1 and counts["failed"] == 0
    assert _state(root, sid, record.WITHDRAWN_SUFFIX) and not _state(root, sid, record.PENDING_SUFFIX)
    header, _ = record.read_entry(record.entry_path(str(root), sid, record.WITHDRAWN_SUFFIX))
    assert "minted child has no run dir" in header["withdraw_reason"] and header["withdrawn_by"] == "drain"
    (withdrawn,) = [n for n in _notices(root, _OWNER) if n["status"] == "withdrawn"]
    assert withdrawn["spool_id"] == sid and "minted child has no run dir" in withdrawn["reason"]


def test_a_dirless_child_is_recomposed_when_the_payload_carries_the_sizing(tmp_path, monkeypatch):
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    calls: list = []
    counts = drain.run(str(root), evaluate=_engine(root, calls, dir_from_call=2), now=time.time() + _STEP)
    assert len(calls) == 2
    assert counts["withdrawn"] == 0 and counts["failed"] == 0
    assert (root / RUN_DIR_ROOT / _PREDECESSOR).is_dir()
    assert not _state(root, sid, record.PENDING_SUFFIX) and not _state(root, sid, record.WITHDRAWN_SUFFIX)


def test_a_child_that_recomposition_leaves_dirless_is_withdrawn_on_the_first_drain_with_one_notice(tmp_path, monkeypatch):
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    calls: list = []
    counts = drain.run(str(root), evaluate=_engine(root, calls), now=time.time() + _STEP)
    _assert_withdrawn_once(root, sid, counts)
    assert len(calls) == 2
    drain.run(str(root), evaluate=_engine(root, calls), now=time.time() + 2 * _STEP)
    assert len(calls) == 2 and len([n for n in _notices(root, _OWNER) if n["status"] == "withdrawn"]) == 1


def test_a_dirless_child_with_no_sizing_in_the_payload_is_withdrawn_on_the_first_drain_without_a_mint(tmp_path, monkeypatch):
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    path = record.entry_path(str(root), sid)
    header, payload = record.read_entry(path)
    parsed = json.loads(payload)
    del parsed["tool_input"]["args"]["sizing"]
    drain._rewrite(path, {**header, "run_id": _PREDECESSOR}, json.dumps(parsed).encode())
    calls: list = []
    counts = drain.run(str(root), evaluate=_engine(root, calls), now=time.time() + _STEP)
    _assert_withdrawn_once(root, sid, counts)
    assert calls == []


_PARENT_ASK = "ask-20261212T124247-acaf1c"


def _parent_named_entry_with_minted_child(tmp_path, monkeypatch):
    """A recovery entry whose header names the parent ask (no run dir) while its payload resumes a child minted with its own run dir."""
    root, sid = _recovery_entry(tmp_path, monkeypatch)
    (root / RUN_DIR_ROOT / _PREDECESSOR).mkdir(parents=True)
    path = record.entry_path(str(root), sid)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "run_id": _PARENT_ASK}, payload)
    assert not (root / RUN_DIR_ROOT / _PARENT_ASK).exists()
    return root, sid


def test_a_minted_child_with_its_own_run_dir_is_resolved_and_never_withdrawn_as_never_cleared(tmp_path, monkeypatch):
    root, sid = _parent_named_entry_with_minted_child(tmp_path, monkeypatch)
    calls: list = []
    fired: list = []
    counts = drain.run(
        str(root), evaluate=_engine(root, calls), now=time.time() + _STEP,
        fire=lambda r, run_id: fired.append(run_id) or {"fire_id": "f1", "state": "running", "execution_started": True},
    )
    assert calls == []
    assert counts["withdrawn"] == 0 and counts["failed"] == 0 and counts["skipped"] == 1
    assert not _state(root, sid, record.WITHDRAWN_SUFFIX)
    header, _ = record.read_entry(record.entry_path(str(root), sid, record.MINTED_SUFFIX))
    assert header["run_id"] == _PREDECESSOR and header["minted_here"] is True
    assert header.get("disposition") != drain.PREDECESSOR_NEVER_CLEARED
    assert "withdrawn" not in {n["status"] for n in _notices(root, _OWNER)}


def test_an_ordinary_submission_with_no_run_dir_still_retries_without_end(tmp_path):
    payload = json.dumps(
        {"tool_name": "Workflow", "session_id": "sess1", "tool_use_id": "tu1", "tool_input": {"name": "ask"}}
    ).encode()
    sid, created = record.spool_ask(str(tmp_path), payload, session_id="sess1", tool_use_id="tu1", reason="engine_unreachable")
    assert created
    base = time.time()
    for attempt in range(1, 9):
        counts = drain.run(str(tmp_path), evaluate=_engine(tmp_path, []), now=base + _STEP * attempt)
        assert counts["failed"] == 1 and counts["withdrawn"] == 0
    assert _state(tmp_path, sid, record.PENDING_SUFFIX) and not _state(tmp_path, sid, record.WITHDRAWN_SUFFIX)
