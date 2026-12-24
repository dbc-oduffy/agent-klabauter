"""The 865282 and 612e96 fixtures compose under the runner cap as a parent driver plus phase children, with nothing dropped.

Production form: `ask_compose.compose_ask_script` over a review-heavy refire at `SPLIT_CAP`, a cap the delivered text of
both fixtures exceeds (they now deliver inside the runner cap unsplit), driven through
`ask_script_bytes_probe.overcap_fixtures_arm`'s fixture builder.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest

from coordinator_core.benchmarks import ask_script_bytes_probe as probe
from coordinator_core.ops.dispatch_emit import ask_compose, ask_compose_split
from coordinator_core.ops.dispatch_emit.tests import _overcap_5d1c33_fixtures as fx
from coordinator_core.warm.caller_context import resolve_caller_context

_PLUGIN_ROOT = resolve_caller_context().plugin_root

pytestmark = pytest.mark.skipif(not _PLUGIN_ROOT, reason="plugin root does not resolve; plan-blitz is unreachable")


@pytest.fixture(scope="module")
def outcomes() -> dict[str, fx.Outcome]:
    with mock.patch.object(ask_compose, "SPLIT_PROVEN", True):
        return {f.name: fx.compose_fixture(f, _PLUGIN_ROOT, cap=fx.SPLIT_CAP) for f in fx.FIXTURES}


@pytest.fixture(scope="module")
def uncapped() -> fx.Outcome:
    return fx.compose_fixture(fx.FIXTURES[0], _PLUGIN_ROOT, cap=10**9)


@pytest.mark.parametrize("fixture", fx.FIXTURES, ids=lambda f: f.name)
def test_the_fixture_composes_a_parent_driver_and_phase_children_at_its_pinned_size(outcomes, fixture):
    outcome = outcomes[fixture.name]
    assert outcome.refusal is None and outcome.script is not None
    assert outcome.bytes <= fx.SPLIT_CAP <= fx.RUNNER_CAP
    assert len(outcome.children) >= 2
    assert "_runPhaseChildren(_PHASE_MANIFEST" in outcome.script
    assert all(k.startswith("state/warp/") for k in outcome.children)


@pytest.mark.parametrize("fixture", fx.FIXTURES, ids=lambda f: f.name)
def test_the_over_cap_row_reports_a_split_with_every_input_delivered(outcomes, fixture):
    outcome = outcomes[fixture.name]
    row = fx.result_row(outcome)
    assert set(row) == {"fixture", "bytes", "under_cap", "parts", "dropped"}
    assert (row["fixture"], row["under_cap"], row["dropped"]) == (fixture.name, True, [])
    assert row["parts"] == 1 + len(outcome.children) and row["bytes"] == outcome.bytes
    json.dumps(row)


def test_a_delivered_compose_drops_nothing_and_a_missing_input_is_named(uncapped):
    assert uncapped.script is not None and uncapped.bytes > fx.SPLIT_CAP
    assert fx.dropped(uncapped) == []
    victim = next(k for k in uncapped.sink if uncapped.reference[k] and uncapped.reference[k] not in uncapped.script)
    del uncapped.sink[victim]
    try:
        assert fx.dropped(uncapped) == [f"staged:{victim}"]
    finally:
        uncapped.sink[victim] = uncapped.reference[victim]


def test_the_probe_prints_one_json_row_per_fixture(monkeypatch, capsys, outcomes):
    monkeypatch.setattr(fx, "compose_fixture", lambda f, plugin_root, cap=fx.SPLIT_CAP: outcomes[f.name])
    assert probe.main(["--overcap-fixtures"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["fixture"] for r in rows] == [f.name for f in fx.FIXTURES]
    assert all(r["under_cap"] is True and r["dropped"] == [] and "over_cap_refusal" not in r for r in rows)


def test_the_split_result_pairs_a_parent_with_children_keyed_by_child_rel():
    result = ask_compose_split.SplitResult(parent="p", children={"a/phases/x.phase-" + "0" * 64 + ".workflow.mjs": "c"})
    assert (result.parent, len(result.children)) == ("p", 1)


def test_a_script_reading_an_unstaged_prompt_is_refused():
    with pytest.raises(ask_compose_split.SplitRefused):
        ask_compose_split.split_over_cap("const a=_readStagedPrompt('p-missing');\n", {}, "state/warp/run")
