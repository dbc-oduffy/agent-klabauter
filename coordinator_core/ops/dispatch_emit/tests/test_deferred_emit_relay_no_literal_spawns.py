from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import op
from coordinator_core.ops.dispatch_emit.tests.test_chain_emit_relay_whole_command import _ASK, _drive_hop, _relay_params
from coordinator_core.ops.dispatch_emit.tests.test_deferred_emit_relay_no_literal import BRIEF_FILE, DIGEST

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]


def test_research_handoff_merge_drops_old_warp_home_and_keeps_spilled_brief(tmp_path):
    carry_id = "defer-0123456789ab"
    record = tmp_path / "state" / "warp" / _ASK
    record.mkdir(parents=True)
    (record / f"{carry_id}.carry.json").write_text(json.dumps({
        "ask_brief_file": BRIEF_FILE,
        "em_context_digest": DIGEST,
        "launcher_child": True,
        "warp_home": str(tmp_path / "state" / "warp"),
    }), encoding="utf-8")
    handoff = {"ask": True, "chain_parent": _ASK, "value_class": "corpus", "ask_brief": "stale"}
    params = _relay_params(_drive_hop(handoff, carry_id, str(tmp_path)))
    reference = params.pop("_chain_carry")
    assert "run_json_parent" not in reference
    emitted = op._prepare_chain_carry(params, reference)
    assert "warp_home" not in emitted and "ask_brief" not in emitted
    assert emitted["ask_brief_file"] == BRIEF_FILE
    assert emitted["em_context_digest"] == DIGEST and emitted["launcher_child"] is True
    assert emitted["value_class"] == "corpus"
