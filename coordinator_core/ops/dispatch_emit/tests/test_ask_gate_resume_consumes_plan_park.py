"""A resume of a run parked after plan consumes the park it recorded; a park waiting on external blockers is kept."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import (
    STOP_AFTER_FILE, record_dir, stop_after_plan_live, write_stop_after_marker,
)
from coordinator_core.ops.dispatch_emit.tests import _same_id_refire_fixture as fx

SUCCESSOR = "warp-2026-12-17-samid-20261217T010101-abcdef"


@pytest.fixture
def parked(tmp_path: Path) -> fx.Parked:
    return fx.parked_run(tmp_path / "repo")


def test_the_own_parked_run_consumes_its_plan_park(parked):
    assert stop_after_plan_live(parked.rd)
    consumed = ask_gate._consume_recorded_plan_park(parked.repo, parked.run_id, None, parked.plan_rel)
    assert consumed == [parked.run_id]
    assert not (parked.rd / STOP_AFTER_FILE).exists()


def test_a_successor_resuming_the_parked_run_drops_its_inherited_marker(parked):
    sd = record_dir(parked.repo, SUCCESSOR)
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "run.json").write_text(json.dumps({"resumed_from": parked.run_id}), encoding="utf-8")
    write_stop_after_marker(sd, "plan", "inherited")
    consumed = ask_gate._consume_recorded_plan_park(parked.repo, SUCCESSOR, parked.run_id, parked.plan_rel)
    assert set(consumed) == {parked.run_id, SUCCESSOR}
    assert not stop_after_plan_live(sd) and not stop_after_plan_live(parked.rd)


def test_a_park_without_a_recorded_plan_is_not_consumed(parked):
    halted_run.write_halt_marker(parked.rd, halted="parked", sizing_rel=parked.sizing_rel, plan_rel=None)
    assert ask_gate._consume_recorded_plan_park(parked.repo, parked.run_id, None, None) == []
    assert stop_after_plan_live(parked.rd)


def test_a_park_with_external_blockers_is_not_consumed(parked, monkeypatch):
    monkeypatch.setattr(halted_run, "_parked_waits_on", lambda rd: ["peer-run"])
    assert ask_gate._consume_recorded_plan_park(parked.repo, parked.run_id, None, parked.plan_rel) == []
    assert stop_after_plan_live(parked.rd)


def test_a_run_that_is_not_parked_keeps_its_marker(parked):
    halted_run.write_halt_marker(parked.rd, halted="refusal", sizing_rel=parked.sizing_rel, plan_rel=parked.plan_rel)
    assert ask_gate._consume_recorded_plan_park(parked.repo, parked.run_id, None, parked.plan_rel) == []
    assert stop_after_plan_live(parked.rd)
