"""An engine recovery refire is never spooled for a sizing whose owner withdrew a minted refire of it: each recovery
mints a new run and spool id, so one withdrawal must stop the next (Mac ca4756: 07655b, 7f80d6, 859c92)."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.ask_spool import record
from coordinator_core.benchmarks import predecessor_never_cleared_replay as replay
from coordinator_core.ops.dispatch_emit import pending_oracle



@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _event(root) -> dict:
    return {"repo": str(root), "delivery_id": "delivery",
            "clearing_witness": {"kind": "run_landed", "ref": "ask-20261104T090000-aaaaaa", "sha": "a" * 40}}


def _withdrawn(root, sizing: str, by: str) -> None:
    base = record.spool_dir(str(root))
    os.makedirs(base, exist_ok=True)
    header = {"spool_id": "feedfacefeedface", "withdrawn_by": by, "withdraw_reason": "recurrence"}
    payload = {"tool_name": "Workflow", "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": sizing}}}
    with open(os.path.join(base, "feedfacefeedface" + record.WITHDRAWN_SUFFIX), "wb") as fh:
        fh.write(json.dumps(header).encode() + b"\n" + json.dumps(payload).encode())


def _clear_pending(root) -> None:
    """`replay.build` already spooled this recovery; drop it so the next spool_refire is judged afresh."""
    for path in record.list_pending(str(root)):
        os.remove(record.entry_path(str(root), path))


def test_an_owner_withdrawal_of_the_sizing_stops_the_next_recovery(tmp_path, monkeypatch):
    root = replay.build(tmp_path / "repo", monkeypatch).root
    _withdrawn(root, replay.SIZING, "owner")
    _clear_pending(root)

    assert pending_oracle.owner_withdrew(root, replay.SIZING) is True
    assert pending_oracle.spool_refire(
        root, replay.PREDECESSOR, replay.SIZING, 5, prior=4, recovery_event=_event(root)) is False
    assert record.list_pending(str(root)) == []


def test_a_withdrawal_not_by_the_owner_or_of_another_sizing_does_not_obstruct(tmp_path, monkeypatch):
    root = replay.build(tmp_path / "repo", monkeypatch).root
    _withdrawn(root, "state/sizings/2026-12/other.yaml", "owner")
    assert pending_oracle.owner_withdrew(root, replay.SIZING) is False
    os.remove(os.path.join(record.spool_dir(str(root)), "feedfacefeedface" + record.WITHDRAWN_SUFFIX))
    _withdrawn(root, replay.SIZING, "drain")
    assert pending_oracle.owner_withdrew(root, replay.SIZING) is False
    _clear_pending(root)
    assert pending_oracle.spool_refire(
        root, replay.PREDECESSOR, replay.SIZING, 5, prior=4, recovery_event=_event(root)) is True
