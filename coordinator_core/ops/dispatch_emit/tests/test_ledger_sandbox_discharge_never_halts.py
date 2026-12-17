"""A register row classified `sandbox_discharge` never halts the ledger check: composed gate and judge agree."""

from __future__ import annotations

import pytest

from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_ROWS = [
    {rr.ROW_ID: "R1", rr.ROW_TEXT: "fix the bug", rr.ROW_ANCHOR: "relayed"},
    {
        rr.ROW_ID: "R2", rr.ROW_TEXT: "publish on the other box", rr.ROW_ANCHOR: "relayed",
        rr.ROW_SANDBOX_DISCHARGE: "live_other_box",
    },
]
_SIZING = {"requirement_register": {"rows": _ROWS}}


def _script(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_: _SIZING)
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1",
        session_id=None, wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub", script_path="x.mjs", **REVIEW_KW,
    )


def test_composed_gate_exempts_the_classified_row_before_any_status_check(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert 'const _sandboxDischarge = {"R2": "live_other_box"};' in script
    body = script.split("const _ledgerBlocking = ", 1)[1].split("});", 1)[0]
    exempt = body.index("Object.hasOwn(_sandboxDischarge, i.id) && i.status !== 'met') return false")
    assert exempt < body.index("status === 'drifted'")
    assert exempt < body.index("status === 'not_met'")


def test_composed_gate_records_the_classified_row_as_em_followup(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "_emFollowups = " in script
    assert "kind: _sandboxDischarge[i.id]" in script
    assert script.count("em_followups: _emFollowups") >= 2


def test_judge_routes_the_unmet_classified_row_to_an_em_followup_and_passes() -> None:
    ledger = rl._ledger_of(_ROWS, False, None)
    verdict = {"items": [
        {"id": "R1", "status": "met", "met_by": ["x"]},
        {"id": "R2", "status": "not_met", "essential": True},
    ]}
    out = rl.judge(ledger, verdict)
    assert out["pass"] is True, out
    assert not out["failures"]
    entry = next(r for r in out["open"] if r["id"] == "R2")
    assert entry["em_followup"] == "live_other_box"


def test_unclassified_unmet_row_still_halts_in_the_judge() -> None:
    ledger = rl._ledger_of(_ROWS, False, None)
    verdict = {"items": [
        {"id": "R1", "status": "not_met", "essential": True},
        {"id": "R2", "status": "not_met", "essential": True},
    ]}
    out = rl.judge(ledger, verdict)
    assert out["pass"] is False
    assert [f["id"] for f in out["failures"]] == ["R1"]
