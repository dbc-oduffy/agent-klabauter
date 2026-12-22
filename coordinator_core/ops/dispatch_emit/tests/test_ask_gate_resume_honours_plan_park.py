"""dispatch.ask_gate's ledger-resume leg parks on a live stop_after=plan marker before stage() writes anything."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit.ask_contract import (
    PARK_SOURCE_REPLY_KEY,
    PARKED_REPLY_KEY,
    STOP_AFTER_PLAN,
    record_dir,
    write_stop_after_marker,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume_ledger_remaining_leg import _halted
from coordinator_core.ops.dispatch_emit.tests.test_refire_after_ledger_halt_executes_unmet_rows_incident import (
    REFIRE_RUN,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _no_stage(monkeypatch, calls):
    def _boom(*a, **k):
        calls.append(k)
        raise AssertionError("stage() must not run under a live plan park")

    monkeypatch.setattr(ask_gate, "stage", _boom)


def test_a_live_plan_marker_parks_the_ledger_resume_without_staging(repo, monkeypatch):  # noqa: F811
    _halted(repo, [f"update {REL}"])
    rd = record_dir(repo, REFIRE_RUN)
    rd.mkdir(parents=True, exist_ok=True)
    write_stop_after_marker(rd, STOP_AFTER_PLAN, "em")
    calls: list = []
    _no_stage(monkeypatch, calls)

    out = ask_gate._handler({"sizing_path": REL, "run_id": REFIRE_RUN}, repo)

    assert out[PARKED_REPLY_KEY] == STOP_AFTER_PLAN, out
    assert out[PARK_SOURCE_REPLY_KEY]["run_id"] == REFIRE_RUN, out
    assert out["plan_path"] == PLAN_REL, out
    assert calls == []
    assert not (rd / "manifest.json").exists()
    assert not list(rd.glob("*claim*")), list(rd.iterdir())


def test_no_marker_still_stages_the_ledger_resume(repo, monkeypatch):  # noqa: F811
    _halted(repo, [f"update {REL}"])
    calls: list = []
    real = ask_gate.stage

    def _spy(*a, **k):
        calls.append(k)
        return real(*a, **k)

    monkeypatch.setattr(ask_gate, "stage", _spy)

    out = ask_gate._handler({"sizing_path": REL, "run_id": REFIRE_RUN}, repo)

    assert PARKED_REPLY_KEY not in out, out
    assert len(calls) == 1
