"""`ask_script_bytes_probe --bare-attribution`: unstaged prose grouping, per-stage block recording and the JSON the probe prints."""

from __future__ import annotations

import json

from coordinator_core.benchmarks import ask_script_bytes_probe as probe

# invariant: imported at collection, before the per-test home quarantine, because it resolves the plugin root at import.
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_raw_script_under_cap  # noqa: F401

_LONG = "x" * 200


def test_unstaged_prose_groups_runs_by_the_next_agent_label_and_skips_short_literals() -> None:
    script = (
        f"agent('{_LONG}' + '{_LONG}', {{label:'alpha'}});\n"
        f"agent('{_LONG}', {{label:'beta'}});\n"
        "agent('short', {label:'gamma'});\n"
        f"const tail = '{_LONG}';\n"
    )
    out = probe.unstaged_prose(script)
    by_label = {r["label"]: r["bytes"] for r in out["by_label"]}
    quoted = len(_LONG) + 2
    assert by_label == {"alpha": 2 * quoted + len(" + "), "beta": quoted, "gamma": quoted}
    assert out["runs"] == 3
    assert out["bytes"] == sum(by_label.values())


def test_a_run_below_the_floor_is_not_counted_and_one_at_the_floor_is() -> None:
    at_floor = "y" * (probe.ATTRIBUTION_PROSE_FLOOR - 2)
    below = "y" * (probe.ATTRIBUTION_PROSE_FLOOR - 3)
    assert probe.unstaged_prose(f"a('{at_floor}', {{label:'k'}});")["runs"] == 1
    assert probe.unstaged_prose(f"a('{below}', {{label:'k'}});")["runs"] == 0


def test_a_literal_with_no_label_after_it_takes_the_last_label_before_it() -> None:
    out = probe.unstaged_prose(f"agent(p, {{label:'first'}});\nconst t = '{_LONG}';\n")
    assert [r["label"] for r in out["by_label"]] == ["first"]
    assert probe.unstaged_prose(f"const t = '{_LONG}';")["by_label"][0]["label"] == "(none)"


def test_block_recorder_sums_what_each_generator_returns_and_restores_it() -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    original = ask_compose._stage_rag_gate_js
    patches = probe._Patches()
    sink: dict = {}
    try:
        probe._record_block_sizes(patches, sink)
        text = ask_compose._stage_rag_gate_js("plan") + ask_compose._stage_rag_gate_js("review")
    finally:
        patches.undo()
    assert ask_compose._stage_rag_gate_js is original
    blocks = probe.per_stage_blocks(sink)["_stage_rag_gate_js"]
    assert blocks["calls"] == 2
    assert blocks["bytes"] == len(text.encode("utf-8"))
    assert [c["arg"] for c in blocks["per_call"]] == ["plan", "review"]


def test_bare_attribution_prints_the_four_measurements_for_the_production_compose(capsys) -> None:
    assert probe.main(["--bare-attribution"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["bare_relayed_base"] > 100_000
    assert out["compose_process_time_s"] > 0
    assert len(out["compose_process_time_samples_s"]) == probe.ATTRIBUTION_CPU_SAMPLES
    assert out["unstaged_prose_bytes"]["bytes"] > 0
    blocks = out["per_stage_block_bytes"]
    assert blocks["_stage_rag_gate_js"]["calls"] >= 1
    assert blocks["_review_recover_js"]["bytes"] > 0
    assert blocks["_chain_emit_params_js"]["bytes"] > 0
