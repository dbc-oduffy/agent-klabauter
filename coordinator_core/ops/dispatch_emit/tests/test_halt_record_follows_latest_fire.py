"""A later fire's terminal halt rewrites halted.json; earlier halts move to history."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run
from coordinator_core.ops.dispatch_emit.returned_halt import land_returned_halt

RUN = "ask-20261210T133144-f97de2"
SIZING = "state/sizings/2026-12/x.yaml"


def _record_dir(tmp_path: Path) -> Path:
    rd = tmp_path / "state" / "warp" / RUN
    rd.mkdir(parents=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    return rd


def _result(halted: str, fire: str, **extra) -> dict:
    return {"fire_id": fire, "halt_commit": extra.pop("halt_commit", None),
            "halted_by": {"halted": halted, "sizing": SIZING, **extra}}


def _read(rd: Path) -> dict:
    return json.loads((rd / "halted.json").read_text(encoding="utf-8"))


def test_later_fire_halt_replaces_current_record_and_keeps_history(tmp_path):
    rd = _record_dir(tmp_path)
    t0 = time.time() - 60
    assert land_returned_halt(rd, _result("research_belt", "fireA"), launched_at=t0) == rd / "halted.json"
    first = _read(rd)
    assert (first["halted"], first["fire_id"]) == ("research_belt", "fireA") and "history" not in first

    later = time.time() - 30
    assert land_returned_halt(rd, _result("ue_retrieval_missing", "fireB", reason="R1 unmet"), launched_at=later)
    now = _read(rd)
    assert (now["halted"], now["fire_id"], now["reason"].startswith("R1 unmet")) == ("ue_retrieval_missing", "fireB", True)
    assert [(h["halted"], h["fire_id"]) for h in now["history"]] == [("research_belt", "fireA")]
    assert "history" not in now["history"][0]

    (row,) = [p for p in halt_pauses.paused_runs(tmp_path)["pauses"] if p["run_id"] == RUN]
    assert row["halt_kind"] == "ue_retrieval_missing"


def test_every_write_stamps_halted_at_over_a_carried_value(tmp_path):
    rd = _record_dir(tmp_path)
    land_returned_halt(rd, _result("research_belt", "fireA"), launched_at=time.time() - 60)
    stale = "2000-01-01T00:00:00.000000+00:00"
    marker = {**_read(rd), "halted_at": stale}
    (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    assert halted_run.mark_superseded(rd, marker, {"kind": "test"})
    now = _read(rd)
    assert now["status"] == "superseded"
    assert datetime.fromisoformat(now["halted_at"]) > datetime.fromisoformat(stale)
    assert datetime.fromisoformat(now["halted_at"]).utcoffset() == timedelta(0)


def test_a_newer_stale_marker_of_another_fire_is_rewritten(tmp_path):
    rd = _record_dir(tmp_path)
    land_returned_halt(rd, _result("research_belt", "fireA"), launched_at=time.time() - 60)
    committed = _result("ue_retrieval_missing", "fireB", halt_commit={"committed": True})
    assert land_returned_halt(rd, committed, launched_at=time.time() - 120) == rd / "halted.json"
    assert _read(rd)["halted"] == "ue_retrieval_missing"


def test_relanding_the_same_fire_and_cause_is_idempotent(tmp_path):
    rd = _record_dir(tmp_path)
    land_returned_halt(rd, _result("research_belt", "fireA"), launched_at=time.time() - 60)
    land_returned_halt(rd, _result("ue_retrieval_missing", "fireB"), launched_at=time.time() - 30)
    before = _read(rd)
    assert land_returned_halt(rd, _result("ue_retrieval_missing", "fireB"), launched_at=time.time() - 30) is None
    assert _read(rd) == before
    assert len(before["history"]) == 1


def test_same_cause_from_another_fire_also_rewrites(tmp_path):
    rd = _record_dir(tmp_path)
    land_returned_halt(rd, _result("research_belt", "fireA"), launched_at=time.time() - 60)
    land_returned_halt(rd, _result("research_belt", "fireB"), launched_at=time.time() - 30)
    now = _read(rd)
    assert now["fire_id"] == "fireB" and [h["fire_id"] for h in now["history"]] == ["fireA"]


def test_same_cause_from_another_fire_drops_the_earlier_fires_refusal_evidence(tmp_path):
    rd = _record_dir(tmp_path)
    evidence = {"leg": "review", "exit_code": 2, "committed": False, "reply": "no"}
    halted_run.write_halt_marker(rd, halted="research_belt", sizing_rel=SIZING, nested_refusal=evidence, fire_id="fireA")
    halted_run.write_halt_marker(rd, halted="research_belt", sizing_rel=SIZING, fire_id="fireA")
    assert _read(rd)["leg"] == "review"
    halted_run.write_halt_marker(rd, halted="research_belt", sizing_rel=SIZING, fire_id="fireB")
    now = _read(rd)
    assert now["fire_id"] == "fireB"
    assert not set(evidence) & now.keys()
    assert now["history"][0]["leg"] == "review"
