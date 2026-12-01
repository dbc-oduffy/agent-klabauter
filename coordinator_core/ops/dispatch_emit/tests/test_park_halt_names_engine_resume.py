"""A stage-wait park halt names the engine's own resume and the status check, never a manual engine-ask refire."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_stage_handle as handle
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_parked_after_plan import _STAGE_WAIT_REPLY
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _halt(monkeypatch: pytest.MonkeyPatch) -> dict:
    return handle._run(handle._script(monkeypatch), _STAGE_WAIT_REPLY)["result"]["halted_by"]


def test_the_park_halt_says_the_engine_resumes_and_names_the_status_check(monkeypatch: pytest.MonkeyPatch) -> None:
    halt = _halt(monkeypatch)
    assert halt["halted"] == HALT_PARKED
    nxt = halt["next_action"]
    assert "The engine resumes this run when ask-blocker-1 lands" in nxt
    assert 'dispatch.stage_wait_status {"run_id": "run-1"}' in nxt
    assert 'dispatch.release_run_token {"run_id": "ask-blocker-1"}' in nxt


def test_the_park_halt_no_longer_tells_the_reader_to_refire(monkeypatch: pytest.MonkeyPatch) -> None:
    nxt = _halt(monkeypatch)["next_action"]
    assert "Workflow(" not in nxt and "engine-ask" not in nxt
    assert "not resumable" not in nxt and "retired" not in nxt
