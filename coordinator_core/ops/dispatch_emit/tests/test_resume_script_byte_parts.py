"""A resume's bound script is measured per part from the halted run's real on-disk state, and stays under the ceiling.

Production form: `measure_sizing_refire` over a repo holding the halted predecessor's notes file, at the real
runner cap, hoisting on. The state is seeded on disk and read back through `dispatch.emit`'s own carried-notes read.
"""

from __future__ import annotations

import pytest

from coordinator_core.benchmarks.ask_script_bytes_probe import refire_notes, seed_halted_run
from coordinator_core.ops.dispatch_emit import compose_size_probe, emit, prompt_fragments
from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _SIZING_REL, _write_sizing
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT

_HALTED = "ask-20261203T155212-5c9eef"
_PART_KEYS = {"plan_blitz", "authoring_constraints", "ruling_clause", "ledger_rows", "revise_notes"}


@pytest.fixture
def _production_inputs(monkeypatch):
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)


def _measure(root, notes: int) -> dict:
    _write_sizing(root)
    if notes:
        seed_halted_run(root, _HALTED, refire_notes(notes))
    return compose_size_probe.measure_sizing_refire(str(root), _SIZING_REL, _HALTED)


def test_byte_parts_name_every_part_and_the_largest(tmp_path, _production_inputs):
    out = _measure(tmp_path, 3)["byte_parts"]
    assert set(out["parts"]) == _PART_KEYS
    assert out["carried_notes"] == 3
    assert out["parts"]["revise_notes"] > 0
    assert out["largest"] == max(out["parts"], key=out["parts"].get)
    assert out["prior_run_carry"] is not None and out["prior_run_carry"] > 0


def test_carried_notes_come_from_the_seeded_predecessor_not_a_fixture_argument(tmp_path, _production_inputs):
    with_state = _measure(tmp_path / "a", 5)["byte_parts"]
    without = _measure(tmp_path / "b", 0)["byte_parts"]
    assert with_state["carried_notes"] == 5
    assert without["carried_notes"] == 0 and without["parts"]["revise_notes"] < with_state["parts"]["revise_notes"]


def test_resume_total_is_under_the_ceiling(tmp_path, _production_inputs):
    out = _measure(tmp_path, 24)
    assert out["refused"] is False
    assert out["total_bytes"] <= ASK_SCRIPT_CEILING_BYTES, f"resume is {out['total_bytes']} bytes; ceiling {ASK_SCRIPT_CEILING_BYTES}"


def test_the_ceiling_check_fails_when_the_cap_is_below_the_total(tmp_path, _production_inputs, monkeypatch):
    _write_sizing(tmp_path)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 1000)
    out = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL, _HALTED)
    assert out["refused"] is True
    assert out["total_bytes"] is None or out["total_bytes"] > 1000
