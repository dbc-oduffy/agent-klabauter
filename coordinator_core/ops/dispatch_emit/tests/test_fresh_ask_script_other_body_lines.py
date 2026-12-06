"""A fresh engine-ask compose of a size L, route plan sizing with five writes stays under the script ceiling.

Production form: `ask_compose.compose_ask_script` over a sizing file, hoisting on, the real runner cap and a
staged-prompt sink, measured through `ask_script_bytes_probe.fresh_l_plan`. The `other body lines` component (the
pooled body lines under 4 KB, pre-hoist) is pinned on its own: it was the largest component of the refused composes.
"""

from __future__ import annotations

import pytest

from coordinator_core.benchmarks.ask_script_bytes_probe import FRESH_L_WRITES, fresh_l_plan
from coordinator_core.ops.dispatch_emit import ask_compose, emit
from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT

OTHER_BODY_LINES_CEILING = 175_000


def _assert_other_body_lines_within(arm: dict, ceiling: int) -> None:
    other = arm["other_body_lines"]
    assert other is not None, f"the 'other body lines' component was not ranked: {arm['components']}"
    assert other <= ceiling, f"'other body lines' is {other} bytes; ceiling {ceiling}; components {arm['components']}"


@pytest.fixture(scope="module")
def fresh() -> dict:
    return fresh_l_plan(plugin_root=_PLUGIN_ROOT)


@pytest.fixture(scope="module")
def fresh_refire() -> dict:
    return fresh_l_plan(notes=3, plugin_root=_PLUGIN_ROOT)


def test_fresh_l_plan_five_writes_total_is_under_the_ceiling(fresh):
    assert fresh["writes"] == len(FRESH_L_WRITES) == 5
    assert fresh["total"] <= ASK_SCRIPT_CEILING_BYTES, f"fresh compose is {fresh['total']} bytes; ceiling {ASK_SCRIPT_CEILING_BYTES}"
    assert fresh["total"] <= emit._WORKFLOW_SCRIPT_BYTE_CAP


def test_other_body_lines_is_ranked_and_under_its_ceiling(fresh):
    _assert_other_body_lines_within(fresh, OTHER_BODY_LINES_CEILING)


def test_refire_with_revise_notes_keeps_other_body_lines_and_total_under_their_ceilings(fresh_refire):
    assert fresh_refire["total"] <= ASK_SCRIPT_CEILING_BYTES
    _assert_other_body_lines_within(fresh_refire, OTHER_BODY_LINES_CEILING)


def test_the_other_body_lines_check_fails_when_the_component_exceeds_its_ceiling(fresh):
    with pytest.raises(AssertionError, match="other body lines"):
        _assert_other_body_lines_within(fresh, fresh["other_body_lines"] - 1)


def test_a_cap_below_the_fresh_total_still_composes_through_the_staging_tier_with_a_sink(fresh, monkeypatch, tmp_path):
    """The other side of the decision: a compose that overflows the cap at the default floor recomposes lower, never refuses with a sink."""
    token = ask_compose._STAGE_FLOOR.set(600)
    try:
        with monkeypatch.context() as baseline:
            baseline.setattr(ask_compose, "_OVERFLOW_STAGE_FLOORS", ())
            total = fresh_l_plan(plugin_root=_PLUGIN_ROOT)["total"]
        refused = fresh_l_plan_at_cap(tmp_path, monkeypatch, total - 1, sink=True)
    finally:
        ask_compose._STAGE_FLOOR.reset(token)
    assert refused is None


def test_a_cap_below_the_fresh_total_refuses_without_a_sink_naming_other_body_lines(fresh, monkeypatch, tmp_path):
    refused = fresh_l_plan_at_cap(tmp_path, monkeypatch, fresh["total"] - 1, sink=False)
    assert refused is not None and "composed ask script is over the Workflow runner's" in refused
    assert "largest inlined component" in refused


def fresh_l_plan_at_cap(tmp_path, monkeypatch, cap: int, sink: bool) -> str | None:
    """The refusal text of a fresh size L compose at `cap` (None when it composes), through `compose_ask_script`."""
    import yaml

    from coordinator_core.ops.dispatch_emit import ask_plan_blitz, ask_roadmap, prompt_fragments
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
    rel ="state/sizings/2026-12/fresh-l-cap.yaml"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"estimate": {"tshirt": "L"}, "route": "plan", "status": "routed", "intent": "cap probe"}), encoding="utf-8")
    plugin_root = _PLUGIN_ROOT
    fragment, schemas = _load_review_inputs("plan")
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", plugin_root or "")
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
    try:
        ask_compose.compose_ask_script(
            repo_root=tmp_path.as_posix(), prompt=None, sizing_rel=rel, run_id="run-fresh-l-cap", session_id=None,
            script_path="scratch/warp/x.mjs", in_run_commit=True, writes=list(FRESH_L_WRITES), staged_out={} if sink else None,
            plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root),
            roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
            review_roster_fragment=fragment, review_stage_schemas=schemas,
        )
    except ask_compose.AskComposeRefused as exc:
        return str(exc)
    return None
