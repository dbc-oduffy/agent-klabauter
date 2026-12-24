"""A ledger-resume gate verdict carrying the parked stage-wait reply ends the composed script parked, never halted refusal."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, HALT_REFUSAL, PARKED_REPLY_KEY, RESUME_LEDGER_LEG_FIELD
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_stage_handle as handle
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401

pytestmark = [pytest.mark.spawns_process]

_BLOCKER = "warp-live-peer-1"
_LEG = {"action": "refire", "writes": ["pkg/a.py"], "unwritable": [], "reason": ""}
_RESUME = {**handle._RESUME, RESUME_LEDGER_LEG_FIELD: _LEG}
_PARKED_REPLY = {
    PARKED_REPLY_KEY: "stage-wait",
    "waiting": {"blockers": [_BLOCKER], "deadline": 1789000000, "last_activity": {}},
    "remedy": "A blocker with old last activity known dead: dispatch.release_run_token.",
}


def test_a_ledger_resume_gate_verdict_with_the_parked_reply_parks_and_never_halts_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    out = handle._run(handle._script(monkeypatch), _PARKED_REPLY, resume=_RESUME)
    halt = out["result"]["halted_by"]
    assert halt["halted"] == HALT_PARKED, halt
    assert halt["halted"] != HALT_REFUSAL
    assert halt["waits_on"] == [_BLOCKER]
    assert _BLOCKER in halt["reason"] and "stage refused" not in str(halt)
    assert "run_token._wake_stage_waiters spools the resume" in halt["next_action"]
    assert 'start with dispatch.resume_paused {"run_id": "run-1"}' in halt["next_action"]
    assert "dispatch.minted_run" not in halt["next_action"]
    assert handle._no_executor(out)
    assert out["result"]["halt_commit"] is not None


def test_a_ledger_resume_gate_verdict_with_a_refusal_error_still_halts_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    out = handle._run(handle._script(monkeypatch), {"error": "some other refusal"}, resume=_RESUME)
    halt = out["result"]["halted_by"]
    assert halt["halted"] == HALT_REFUSAL, halt
    assert "some other refusal" in halt["reason"]
