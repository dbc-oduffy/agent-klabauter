"""A chain hop naming the child's own first-leg run resumes that child once and the parent result marks it resumed; any other started run, or the same run after its resume, still fails by name."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit.tests.test_launcher_child_m_plus_chains_incident import (
    _CHILD_M_PLUS,
    _REFIRE,
    _drive,
    _good_chain,
)
from coordinator_core.ops.dispatch_emit.tests.test_multi_ask_child_self_hop import _RECOMPOSE, _script_started_under_recompose


@pytest.mark.spawns_process
def test_a_launcher_second_hop_naming_the_childs_first_leg_run_resumes_it_and_marks_it_resumed(tmp_path):
    chains = [_good_chain(tmp_path, "ask-r1"), _good_chain(tmp_path, _RECOMPOSE)]
    out = _drive(_script_started_under_recompose(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS, {"done": True}], chains)
    assert out["r"]["status"] == "ok", out["r"]
    assert out["r"]["result"]["resumed"] == [_RECOMPOSE]
    assert [c["scriptPath"].rsplit("/", 1)[1] for c in out["calls"]] == [
        f"{_RECOMPOSE}.workflow.mjs", "ask-r1.workflow.mjs", f"{_RECOMPOSE}.workflow.mjs",
    ]


@pytest.mark.spawns_process
def test_a_launcher_run_that_never_resumed_carries_no_resumed_mark(tmp_path):
    out = _drive(_script_started_under_recompose(tmp_path), [_CHILD_M_PLUS, {"done": True}], _good_chain(tmp_path, "ask-r1"))
    assert out["r"]["status"] == "ok" and "resumed" not in out["r"]["result"]


@pytest.mark.spawns_process
def test_a_launcher_hop_naming_the_run_the_first_hop_started_still_fails_by_name(tmp_path):
    chains = [_good_chain(tmp_path, "ask-r1"), _good_chain(tmp_path, "ask-r1")]
    out = _drive(_script_started_under_recompose(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS], chains)
    assert out["r"]["status"] == "failed" and _REFIRE in out["r"]["error"]
    assert "ask-r1" in out["r"]["error"] and len(out["calls"]) == 2
