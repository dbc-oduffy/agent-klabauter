"""A ledger resume whose stage overlaps a live run parks as stage-wait; any other stage refusal stays an error."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit.ask_contract import PARKED_REPLY_KEY
from coordinator_core.ops.dispatch_emit.ask_gate import _handler
from coordinator_core.ops.dispatch_emit.ask_stage import STAGE_WAIT_PARKED, AskStageError, StageWaiting
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_ledger_stages import _wired_commands_pass  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_resume_e2e import (  # noqa: F401
    SIZING,
    _met_out_of_band,
    halted,
    repo,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

PARAMS = {"sizing_path": SIZING, "run_id": "newrun", "writes": ["a.py"], "stage_act": True}


def test_stage_wait_overlap_parks_the_ledger_resume(halted, monkeypatch) -> None:  # noqa: F811
    _met_out_of_band(halted)

    def park(*_a, **_k):
        raise StageWaiting("stage-wait: writes overlap live run peer", {"blockers": ["peer"], "deadline": 5})

    monkeypatch.setattr(ask_gate, "stage", park)
    out = _handler(dict(PARAMS), repo_root=halted)

    assert out.get("halt") is None, out
    assert out[PARKED_REPLY_KEY] == STAGE_WAIT_PARKED
    assert out["waiting"]["blockers"] == ["peer"]
    assert "manifest" not in out and "manifest_handle" not in out
    assert out["stage_reply"][PARKED_REPLY_KEY] == STAGE_WAIT_PARKED
    assert "error" not in out["stage_reply"]


def test_other_stage_refusal_stays_an_error(halted, monkeypatch) -> None:  # noqa: F811
    _met_out_of_band(halted)

    def refuse(*_a, **_k):
        raise AskStageError("some other refusal")

    monkeypatch.setattr(ask_gate, "stage", refuse)
    out = _handler(dict(PARAMS), repo_root=halted)

    assert out["manifest"] == {"error": "some other refusal"}
    assert PARKED_REPLY_KEY not in out
    assert out["stage_reply"] == {"error": "some other refusal"}
