"""Incident: the launchers of ask-20261130T222756-b98155 and e6de98-2 ended "the chained run returned a second hand-off"; both launchers now follow it, capped at two."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY
from coordinator_core.ops.dispatch_emit.tests.test_launcher_child_m_plus_chains_incident import (
    _CHILD_M_PLUS,
    _HANDOFF,
    _REFIRE,
    _drive,
    _good_chain,
    _script,
)


def test_both_launcher_scripts_render_the_same_two_hop_cap(tmp_path):
    deferred = mod._write_deferred_script(tmp_path, {"ask": "x", "session_id": ""}).read_text(encoding="utf-8")
    launcher = _script(tmp_path)
    for text in (deferred, launcher):
        assert "const MAX_CHAIN_HOPS = 2;" in text
        assert "the chained run returned a third hand-off" in text
        assert "the chained run returned a second hand-off" not in text


@pytest.mark.spawns_process
def test_the_second_hop_emits_with_the_chained_run_as_its_parent(tmp_path):
    chains = [_good_chain(tmp_path), _good_chain(tmp_path, "ask-r3")]
    out = _drive(_script(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS, {"done": True}], chains)
    assert out["r"]["status"] == "ok"
    first, second = (e["prompt"] for e in out["emits"])
    assert '"chain_parent":"ask-r1"' in first
    assert '"chain_parent":"ask-r2"' in second and '"launcher_child":true' in second


@pytest.mark.spawns_process
def test_a_second_hop_naming_a_run_already_started_in_the_chain_is_refused(tmp_path):
    out = _drive(_script(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS], [_good_chain(tmp_path), _good_chain(tmp_path)])
    assert out["r"]["status"] == "failed"
    assert "fresh" in out["r"]["error"] or "already started in this chain" in out["r"]["error"]
    assert _REFIRE in out["r"]["error"]
    assert len(out["calls"]) == 2


@pytest.mark.spawns_process
def test_a_second_hand_off_that_already_carries_a_script_path_is_started_without_an_emit(tmp_path):
    carried = {CHAIN_HANDOFF_KEY: {**_HANDOFF, "path": _good_chain(tmp_path, "ask-r3")["path"]}}
    out = _drive(_script(tmp_path), [_CHILD_M_PLUS, carried, {"done": True}], _good_chain(tmp_path))
    assert out["r"]["status"] == "ok"
    assert [c["scriptPath"].rsplit("/", 1)[1] for c in out["calls"]] == [
        "ask-r1.workflow.mjs", "ask-r2.workflow.mjs", "ask-r3.workflow.mjs",
    ]
    assert len(out["emits"]) == 1


@pytest.mark.spawns_process
def test_a_second_hop_whose_emit_fails_names_the_refire(tmp_path):
    out = _drive(_script(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS], [_good_chain(tmp_path), {"__throw": True}])
    assert out["r"]["status"] == "failed"
    assert "emit threw" in out["r"]["error"] and _REFIRE in out["r"]["error"]
    assert len(out["calls"]) == 2
