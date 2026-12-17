"""A register row classified `sandbox_discharge` never blocks the composed ledger-check and is recorded as an em_followup."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import _sandbox_discharge_rows, compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_SIZING = {
    "requirement_register": {
        "rows": [
            {"id": "R1", "source_text": "fix the bug"},
            {"id": "R2", "source_text": "publish it", "sandbox_discharge": "external_publish"},
            {"id": "R3", "source_text": "ask the PM", "sandbox_discharge": "needs_pm", "anchor": "relayed"},
            {"id": "R4", "source_text": "the PM's words", "sandbox_discharge": "needs_pm", "anchor": "pm_verbatims"},
            {"id": "R5", "source_text": "bad kind", "sandbox_discharge": "bogus"},
        ]
    }
}


def _script(monkeypatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_: _SIZING)
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1",
        session_id=None, wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub", script_path="x.mjs", **REVIEW_KW,
    )


def test_only_classified_non_pm_rows_are_derived(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_: _SIZING)
    assert _sandbox_discharge_rows("REPO", "x.yaml") == {"R2": "external_publish", "R3": "needs_pm"}
    assert _sandbox_discharge_rows("REPO", None) == {}


def test_unloadable_sizing_derives_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def _refuse(*_):
        raise OSError("gone")

    monkeypatch.setattr(ask_compose, "load_sizing_effective", _refuse)
    assert _sandbox_discharge_rows("REPO", "x.yaml") == {}


def test_composed_gate_exempts_classified_unmet_rows_before_any_status_check(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    literal = 'const _sandboxDischarge = ' + json.dumps({"R2": "external_publish", "R3": "needs_pm"}) + ';'
    assert literal in script
    body = script.split("const _ledgerBlocking = ", 1)[1].split("});", 1)[0]
    exempt = "Object.hasOwn(_sandboxDischarge, i.id) && i.status !== 'met') return false;"
    assert exempt in body
    assert body.index(exempt) < body.index("status === 'drifted'")
    assert body.index(exempt) < body.index("status === 'not_met'")


def test_met_classified_row_is_not_exempted_by_a_blanket_id_test(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _script(monkeypatch).split("const _ledgerBlocking = ", 1)[1].split("});", 1)[0]
    assert "_sandboxDischarge.includes" not in body
    assert "i.status !== 'met'" in body


def test_em_followups_recorded_on_verify_outcome_and_returned_result(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "let _emFollowups = [];" in script
    assert "_emFollowups = (_ledger?.items ?? []).filter(" in script
    assert "({ id: i.id, kind: _sandboxDischarge[i.id] })" in script
    assert "ledger_verdict = { conflicts: Array.isArray(_ledger.conflicts) ? _ledger.conflicts : [], em_followups: _emFollowups," in script
    assert "incomplete: _incompleteChunks, em_followups: _emFollowups, " in script
