"""An engine placeholder driver (pending-oracle and kin) never blocks a refire; a real live owner still does."""

import json

import pytest

from coordinator_core import session_hub_path
from coordinator_core.ops.dispatch_emit import ask_contract, resume_gate
from coordinator_core.ops.dispatch_emit.resume_gate import ResumeRefused
from coordinator_core.session import external_registry, liveness

RUN = "ask-20261210T100000-aaaaaa"
CALLER = "caller-session"
REAL = "01a2556f-fdc7-7611-ada6-f822ebe243f0"


def _make_run(root, **stage):
    rd = ask_contract.record_dir(root, RUN)
    rd.mkdir(parents=True)
    (rd / ask_contract.RUN_STAGE_FILE).write_text(json.dumps({"stage": "commit", **stage}), encoding="utf-8")
    return rd


@pytest.fixture
def live_world(tmp_path, monkeypatch):
    monkeypatch.setattr(session_hub_path, "hub_for_common", lambda _: tmp_path)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a: (True, "stable-pid"))
    monkeypatch.setattr(external_registry, "lookup", lambda *a, **k: None)
    return tmp_path


def _rows(rd):
    return [json.loads(x) for x in (rd / "takeover.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("label", sorted(resume_gate.ENGINE_PLACEHOLDER_SESSIONS))
def test_placeholder_driver_passes_with_an_automatic_takeover_row(live_world, label):
    rd = _make_run(live_world, session_id=label)
    resume_gate.gate_resume(live_world, RUN, CALLER, {}, None)
    row = _rows(rd)[-1]
    assert row["from_session"] == label and row["to_session"] == CALLER
    assert row["automatic"] is True and row["liveness_basis"] == "engine-placeholder"
    assert row["evidence"] == {"placeholder": label}
    assert row["reason"] == f"automatic takeover: engine placeholder driver {label}"


def test_placeholder_driver_with_a_live_real_owner_still_refuses(live_world):
    _make_run(live_world, session_id="pending-oracle", driver_session_ids=[REAL])
    with pytest.raises(ResumeRefused) as exc:
        resume_gate.gate_resume(live_world, RUN, CALLER, {}, None)
    assert exc.value.reason == resume_gate.REFUSE_FOREIGN_DRIVER and REAL in str(exc.value)


def test_real_driver_with_a_placeholder_co_owner_still_refuses_on_the_real_driver(live_world):
    _make_run(live_world, session_id=REAL, driver_session_ids=["pending-oracle"])
    with pytest.raises(ResumeRefused) as exc:
        resume_gate.gate_resume(live_world, RUN, CALLER, {}, None)
    assert REAL in str(exc.value)


def test_real_foreign_live_driver_refuses_unchanged(live_world):
    _make_run(live_world, session_id=REAL)
    with pytest.raises(ResumeRefused) as exc:
        resume_gate.gate_resume(live_world, RUN, CALLER, {}, None)
    assert exc.value.reason == resume_gate.REFUSE_FOREIGN_DRIVER


def test_placeholder_driver_with_a_dead_real_owner_takes_over_and_names_it(live_world, monkeypatch):
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a: (False, "stable-pid"))
    rd = _make_run(live_world, session_id="pending-oracle", driver_session_ids=[REAL])
    resume_gate.gate_resume(live_world, RUN, CALLER, {}, None)
    row = _rows(rd)[-1]
    assert row["liveness_basis"] == "engine-placeholder"
    assert [d["session"] for d in row["other_dead_drivers"]] == [REAL]


def test_is_engine_placeholder_names_only_the_three_labels():
    assert all(resume_gate.is_engine_placeholder(s) for s in ("pending-oracle", "stranded-wait", "unlanded-ask"))
    assert not resume_gate.is_engine_placeholder(REAL)
    assert not resume_gate.is_engine_placeholder(None)
