"""An M+ refire whose gate reply carries `resume_plan`, `resume_rows` and the gate op's own `stage_reply` folds that
manifest and runs the execute wave without plan-blitz; a fresh M+ ask keeps plan-blitz. The whole composed script
runs under node with every agent leg stubbed by label."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_ledger_resume_restage import (
    _DISK,
    _PLAN,
    _SIZING,
    _labels,
    _run,
    _script,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import (  # noqa: F401
    stage_reply,
    stage_root,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SENTINEL_BLITZ = (
    "  async function planBlitz(args) {\n"
    "    await agent('plan-blitz was called', { label: 'blitz-called' });\n"
    "    return { ready: [] };\n"
    "  }"
)


def _gate(**over) -> dict:
    return {
        "arm": "m_plus", "halt": None, "baton": None, "resume_ledger": None, "resume_plan": _PLAN,
        "resume_rows": ["C1"], "tshirt": "M", "route": "plan", "stage_reply": stage_reply(_DISK),
        "sizing_path": _SIZING, "run_id": "run-1", **over,
    }


def _m_plus_script(monkeypatch, gate: dict) -> str:
    # The unhoisted script (autouse HOIST_ENABLED=False) is asserted on literally; lift the runner cap as the
    # literal-text modules do. The gate verdict is embedded so no compose-time gate runs against a fake root.
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    return _script(monkeypatch, wrap_stage=lambda _t: (_SENTINEL_BLITZ, ["Size", "Plan"]), gate_reply=gate)


def _run_gate(monkeypatch, **over) -> dict:
    gate = _gate(**over)
    return _run(_m_plus_script(monkeypatch, gate), gate=gate)


def test_an_m_plus_resume_with_the_gate_staged_manifest_folds_it_and_reaches_execute(monkeypatch):
    out = _run_gate(monkeypatch)
    labels = _labels(out)
    halted = out["result"]["halted_by"]
    assert "no folded stage manifest" not in str(halted), halted
    assert "work:C1" in labels, labels
    assert out["result"]["plan"] == _PLAN


def test_the_folded_m_plus_resume_never_runs_plan_blitz_or_the_chain_legs(monkeypatch):
    labels = _labels(_run_gate(monkeypatch))
    assert "blitz-called" not in labels and "plan" not in labels, labels
    assert not {"ledger-replan", "ready-restage", "manifest-read"} & set(labels), labels


def test_a_resume_reply_with_no_stage_reply_still_halts_unfolded(monkeypatch):
    out = _run_gate(monkeypatch, stage_reply=None)
    assert out["result"]["halted_by"] is not None
    assert "work:C1" not in _labels(out)


def test_a_fresh_m_plus_reply_keeps_plan_blitz_and_folds_nothing(monkeypatch):
    out = _run_gate(monkeypatch, resume_plan=None, resume_rows=None, stage_reply=None)
    labels = _labels(out)
    assert "blitz-called" in labels, labels
    assert "work:C1" not in labels
    assert str(out["result"]["halted_by"]["reason"]).startswith("plan-blitz reported no ready plan")


def test_a_fresh_m_plus_reply_carrying_a_stage_reply_without_resume_rows_is_not_folded(monkeypatch):
    out = _run_gate(monkeypatch, resume_rows=None)
    assert "blitz-called" in _labels(out)
    assert "work:C1" not in _labels(out)

