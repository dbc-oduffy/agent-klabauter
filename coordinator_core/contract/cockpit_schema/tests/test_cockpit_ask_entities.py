from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from coordinator_core.contract.cockpit_schema import ENTITY_SCHEMAS
from coordinator_core.contract.cockpit_schema.emit_schema import emit_schemas
from coordinator_core.contract.cockpit_schema.entities import (
    DeliveryVerdictSummary,
    RulingSummary,
    SizingSummary,
    SnapshotEnvelope,
    WorkflowRun,
)
from pathlib import Path

SIZING = {
    "path": "state/sizings/2026-10-24-x.yaml",
    "intent": "do x",
    "route": "plan",
    "tshirt": "M",
    "status": "accepted",
    "xl_exit": None,
    "created": "2026-10-24",
    "exit_criterion_accepted": True,
    "linked_plan": None,
    "resolution": "unresolved",
}
RUN = {
    "run_id": "ask-20261024T005815-667dbd",
    "stage": "staged",
    "status": "live",
    "sizing_rel": "state/sizings/2026-10-24-x.yaml",
    "session_id": None,
    "started_at": "2026-10-24T01:00:00Z",
    "last_activity_at": "2026-10-24T01:05:00Z",
    "steps_planned": 8,
    "outcome": None,
}
VERDICT = {
    "path": "state/delivery-verdicts/2026-10/a.md",
    "kind": "delivery-verdict",
    "observed_at": "2026-10-24T01:00:00Z",
    "plan_id": "pln-x-6b5214",
    "head_sha": "4ba0507e609b3b251bba89c61a54e2902ffc9a46",
    "recorded_at": "2026-10-03T21:13:23.358699Z",
    "session_id": "",
    "supersedes": "state/runs/r.md",
    "tests": {"status": "pass", "run": 3, "failed": 0, "skipped": True, "sidecar": None},
    "delivery": {"verdict": "PASS", "unbacked": [{"claim": "c", "anchor": "a"}]},
    "criterion": {"status": "indeterminate", "observation": "o", "sidecar": None},
    "foreign_claims": [],
}
RULING_FENCED = {
    "path": "state/apm-rulings/a.md",
    "observed_at": "2026-10-24T01:00:00Z",
    "title": "t",
    "from": "apm",
    "created": "2026-10-23",
    "source": "plan",
    "decision": "hold",
    "pm_must_see": False,
}
RULING_FENCELESS = {
    **{k: None for k in ("title", "from", "created", "source", "decision", "pm_must_see")},
    "path": "state/apm-rulings/b.md",
    "observed_at": "2026-10-24T01:00:00Z",
}

PINNED_REQUIRED = {
    "sizing-summary": set(SIZING),
    "workflow-run": set(RUN),
    "delivery-verdict-summary": set(VERDICT),
    "ruling-summary": set(RULING_FENCED),
}
MODELS = {
    "sizing-summary": (SizingSummary, SIZING),
    "workflow-run": (WorkflowRun, RUN),
    "delivery-verdict-summary": (DeliveryVerdictSummary, VERDICT),
    "ruling-summary": (RulingSummary, RULING_FENCED),
}


@pytest.mark.parametrize("name", list(MODELS))
def test_registered_and_round_trips(name) -> None:
    model, fixture = MODELS[name]
    assert ENTITY_SCHEMAS[name] is model
    parsed = model.model_validate(fixture)
    assert model.model_validate(parsed.model_dump(by_alias=True)) == parsed


@pytest.mark.parametrize(
    "patch",
    [
        {"kind": "criterion-rejudge", "delivery": None, "tests": None, "supersedes": None},
        {"kind": "tests-reverify", "delivery": None, "criterion": None, "head_sha": None, "supersedes": None},
        {"delivery": {"verdict": None, "unbacked": []}},
    ],
)
def test_verdict_blocks_a_record_kind_lacks_are_null(patch) -> None:
    parsed = DeliveryVerdictSummary.model_validate({**VERDICT, **patch})
    assert parsed.model_dump(include=set(patch)) == patch


def test_fenceless_ruling_all_optional_keys_null() -> None:
    r = RulingSummary.model_validate(RULING_FENCELESS)
    assert r.title is None and r.from_ is None and r.pm_must_see is None


@pytest.mark.parametrize("name", list(MODELS))
def test_extra_key_refused(name) -> None:
    model, fixture = MODELS[name]
    with pytest.raises(ValidationError):
        model.model_validate({**fixture, "appetite": "x"})


@pytest.mark.parametrize(
    "model,fixture,patch",
    [
        (SizingSummary, SIZING, {"resolution": "bogus"}),
        (WorkflowRun, RUN, {"stage": "bogus"}),
        (WorkflowRun, RUN, {"started_at": "yesterday"}),
        (WorkflowRun, RUN, {"scope": "bogus"}),
        (DeliveryVerdictSummary, VERDICT, {"kind": "bogus"}),
    ],
)
def test_invalid_refused(model, fixture, patch) -> None:
    with pytest.raises(ValidationError):
        model.model_validate({**fixture, **patch})


def test_emitted_required_is_exactly_the_pinned_set(tmp_path: Path) -> None:
    emit_schemas({n: m for n, (m, _) in MODELS.items()}, out_dir=tmp_path)
    for name, pinned in PINNED_REQUIRED.items():
        doc = json.loads((tmp_path / f"{name}.schema.json").read_text(encoding="utf-8"))
        assert set(doc["required"]) == pinned
        assert doc["additionalProperties"] is False


def test_envelope_arrays_optional_and_verdicts_rulings_absent(tmp_path: Path) -> None:
    emit_schemas({"snapshot-envelope": SnapshotEnvelope}, out_dir=tmp_path)
    doc = json.loads((tmp_path / "snapshot-envelope.schema.json").read_text(encoding="utf-8"))
    for key in ("sizings", "workflow_runs"):
        assert doc["properties"][key]["type"] == "array"
        assert key not in doc["required"]
    assert not {"delivery_verdicts", "verdicts", "rulings"} & set(doc["properties"])


C8_FIELDS = ("fire_id", "parent_run_id", "worker_session_id")


def test_workflow_run_old_row_without_c8_fields_validates() -> None:
    assert not set(C8_FIELDS) & set(RUN)
    run = WorkflowRun.model_validate(RUN)
    assert all(getattr(run, k) is None for k in C8_FIELDS)


def test_workflow_run_c8_fields_accepted_and_session_id_kept() -> None:
    row = {**RUN, "fire_id": "f1", "parent_run_id": "p1", "worker_session_id": "w1"}
    run = WorkflowRun.model_validate(row)
    assert (run.fire_id, run.parent_run_id, run.worker_session_id) == ("f1", "p1", "w1")
    assert run.session_id == RUN["session_id"]


def test_workflow_run_scope_is_optional_and_closed(tmp_path: Path) -> None:
    assert WorkflowRun.model_validate(RUN).scope is None
    assert WorkflowRun.model_validate({**RUN, "scope": "machine"}).scope == "machine"
    emit_schemas({"workflow-run": WorkflowRun}, out_dir=tmp_path)
    doc = json.loads((tmp_path / "workflow-run.schema.json").read_text(encoding="utf-8"))
    assert doc["properties"]["scope"] == {"type": "string", "enum": ["repo", "machine"]}
    assert "scope" not in doc["required"]


def test_workflow_run_c8_fields_emitted_non_required(tmp_path: Path) -> None:
    emit_schemas({"workflow-run": WorkflowRun}, out_dir=tmp_path)
    doc = json.loads((tmp_path / "workflow-run.schema.json").read_text(encoding="utf-8"))
    for key in C8_FIELDS:
        assert doc["properties"][key] == {"type": "string"}
        assert key not in doc["required"]
