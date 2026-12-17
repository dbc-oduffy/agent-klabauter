"""A refire whose spine rows are all landed, em-leg-met, em-discharged or credited closes through the all-landed
ledger resume with a zero-row manifest, not the zero-dispatchable refusal. Fixtures carry literals."""

from __future__ import annotations

import json

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_gate, run_credit
from coordinator_core.ops.dispatch_emit.ask_contract import ALL_LANDED_HALT_KIND, RESUME_LEDGER_KIND_FIELD, record_dir
from coordinator_core.ops.dispatch_emit.reply_sidecar import read_reply
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.ops.dispatch_emit.tests.test_refire_zero_dispatchable_already_landed_incident import (
    REFIRE_RUN,
    ZERO_ROWS,
    _checkpoint,
    _init,
    _register,
    _write_plan,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

CREDIT_RUN = "ask-20261021T100000-aaaaaa"
_LEG = {"recorded_at": "2026-12-15T10:00:00Z", "text": "live-verified by the EM"}
_ROWS = [
    ("C1", "open", ["R1"], None),
    ("S1", "open", ["R2"], "em"),
    ("V1", "open", ["R2"], "em"),
    ("V3", "open", ["R2"], "em"),
    ("F1", "open", ["R1"], None),
]


def _sidecar(repo, *, leg_ids, discharged):
    doc: dict = {"rows": {i: [_LEG] for i in leg_ids}}
    if discharged:
        doc["em_discharged"] = {
            i: {"recorded_at": "2026-12-15T10:00:00Z", "text": "live-verified by the EM"} for i in discharged
        }
    (repo / PLAN_REL).with_suffix(".evidence.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def _credit_f1(repo):
    rec = record_dir(repo, CREDIT_RUN)
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run.json").write_text(json.dumps({"sizing_rel": REL}), encoding="utf-8")
    (rec / "manifest.json").write_text(json.dumps({"rows": [{"id": "F1"}]}), encoding="utf-8")
    run_credit.record(rec, [{"chunk": "F1", "evidence": "landed under another run"}], "2026-12-15T10:00:00Z")


def _incident_repo(repo, *, leg_ids):
    _put(repo, tshirt="L", route="plan", accepted=ACCEPTED, plan=PLAN_REL, requirement_register=_register(["R1", "R2"]))
    _init(repo)
    _write_plan(repo, _ROWS)
    _checkpoint(repo, ["C1"], "wave1")
    _sidecar(repo, leg_ids=leg_ids, discharged=["V3"])
    _credit_f1(repo)


def test_every_spine_row_closed_closes_with_a_zero_row_manifest(repo):  # noqa: F811
    _incident_repo(repo, leg_ids=["S1", "V1"])
    out = ask_gate._handler({"sizing_path": REL, "run_id": REFIRE_RUN}, repo)
    assert out.get("halt") is None, out
    assert out["resume_ledger"][RESUME_LEDGER_KIND_FIELD] == ALL_LANDED_HALT_KIND, out
    assert read_reply(repo, out["manifest_handle"])["rows"] == [], out
    assert ZERO_ROWS not in json.dumps(out, default=str)


def test_an_em_row_without_leg_evidence_does_not_close_the_spine(repo):  # noqa: F811
    """V1 still owes its EM leg: the refire neither takes the all-landed close nor stages a zero-row manifest."""
    _incident_repo(repo, leg_ids=["S1"])
    out = ask_gate._handler({"sizing_path": REL, "run_id": REFIRE_RUN}, repo)
    assert not out.get("resume_ledger") and "manifest_handle" not in out and "manifest" not in out, out
    halt = out.get("halt")
    if halt is None:
        assert out["resume_rows"] == ["V1"], out
    else:
        assert "V1" in halt["reason"], out
