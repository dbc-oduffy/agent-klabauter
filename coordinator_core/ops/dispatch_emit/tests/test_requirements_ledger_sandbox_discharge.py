"""requirements_ledger.judge: a classified (`sandbox_discharge`) unmet row is an EM follow-up, never a failure."""

from __future__ import annotations

import pytest

from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl


def _ledger(anchor2="relayed", kind="live_other_box", all_of=True):
    return rl.Ledger(
        items=(
            rl.Item(id="R1", text="do the thing", origin="pm", at="t", anchor="relayed"),
            rl.Item(id="R2", text="publish it", origin="pm", at="t", anchor=anchor2, sandbox_discharge=kind),
        ),
        all_of_pm_ask=all_of,
    )


MET_R1 = {"id": "R1", "status": "met", "met_by": ["x"]}


@pytest.mark.parametrize("kind", rr.SANDBOX_DISCHARGE_KINDS)
def test_classified_not_met_row_is_open_em_followup(kind):
    verdict = {"items": [MET_R1, {"id": "R2", "status": "not_met", "essential": True}]}
    out = rl.judge(_ledger(kind=kind), verdict)
    assert out["pass"], out
    assert not out["failures"]
    entry = next(r for r in out["open"] if r["id"] == "R2")
    assert entry["em_followup"] == kind
    assert entry["reason"] == f"sandbox-discharge: {kind}"


def test_classified_unjudged_row_is_open_em_followup():
    out = rl.judge(_ledger(), {"items": [MET_R1]})
    assert out["pass"], out
    assert any(r["id"] == "R2" and r["em_followup"] == "live_other_box" for r in out["open"])


def test_needs_pm_entry_surfaces_to_pm():
    out = rl.judge(_ledger(kind="needs_pm"), {"items": [MET_R1]})
    entry = next(r for r in out["open"] if r["id"] == "R2")
    assert entry["surface"] == "pm"


def test_other_kinds_carry_no_pm_surface():
    out = rl.judge(_ledger(kind="external_publish"), {"items": [MET_R1]})
    entry = next(r for r in out["open"] if r["id"] == "R2")
    assert "surface" not in entry


def test_classified_met_row_is_judged_normally():
    out = rl.judge(_ledger(), {"items": [MET_R1, {"id": "R2", "status": "met", "met_by": ["y"]}]})
    assert out["pass"], out
    assert not any(r["id"] == "R2" for r in out["open"])


def test_classified_pm_obligation_unmet_still_fails():
    out = rl.judge(_ledger(anchor2="pm_verbatims"), {"items": [MET_R1, {"id": "R2", "status": "not_met", "essential": True}]})
    assert not out["pass"]
    assert [f["id"] for f in out["failures"]] == ["R2"]
    assert not any("em_followup" in r for r in out["open"])


def test_unclassified_not_met_still_fails():
    out = rl.judge(_ledger(kind=""), {"items": [MET_R1, {"id": "R2", "status": "not_met", "essential": True}]})
    assert not out["pass"]
    assert [f["id"] for f in out["failures"]] == ["R2"]


def test_ledger_of_reads_the_field_and_drops_unknown_kinds():
    rows = [
        {rr.ROW_ID: "R1", rr.ROW_TEXT: "a", rr.ROW_ANCHOR: "relayed", rr.ROW_SANDBOX_DISCHARGE: "needs_pm"},
        {rr.ROW_ID: "R2", rr.ROW_TEXT: "b", rr.ROW_ANCHOR: "relayed", rr.ROW_SANDBOX_DISCHARGE: "bogus"},
        {rr.ROW_ID: "R3", rr.ROW_TEXT: "c", rr.ROW_ANCHOR: "relayed"},
    ]
    ledger = rl._ledger_of(rows, False, None)
    assert [i.sandbox_discharge for i in ledger.items] == ["needs_pm", "", ""]
