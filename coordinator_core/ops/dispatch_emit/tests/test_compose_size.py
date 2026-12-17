"""component_sizes ranks parts by utf-8 bytes; cap_refusal names the largest; the probe prints JSON."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit.compose_size import cap_refusal, component_sizes
import pytest


def test_component_sizes_counts_utf8_bytes_descending() -> None:
    assert component_sizes({"a": "xx", "b": "é" * 3, "c": ""}) == [("b", 6), ("a", 2), ("c", 0)]


def test_cap_refusal_names_total_cap_and_largest_component() -> None:
    msg = cap_refusal(600, 524288, component_sizes({"base": "x" * 5, "blitz": "x" * 9}))
    assert msg == (
        "composed ask script is over the Workflow runner's 524288-byte cap: 600 bytes; "
        "largest inlined component blitz (9 bytes); split: 1 parts, moving blitz out first"
    )


def test_cap_refusal_names_a_split_by_part_count_and_component() -> None:
    msg = cap_refusal(1100000, 524288, [("blitz", 900000), ("base", 5)])
    assert "split: 3 parts, moving blitz out first" in msg


def test_cap_refusal_for_a_writes_component_says_to_narrow_writes() -> None:
    msg = cap_refusal(600000, 524288, [("carried writes list", 900000), ("base", 5)])
    assert msg.endswith("split: narrow writes to the merge overlap")
    assert "moving" not in msg


def test_body_components_rank_carried_context_lines_apart_from_other_body_lines() -> None:
    from coordinator_core.ops.dispatch_emit.ask_brief import EM_BRIEF_VAR
    from coordinator_core.ops.dispatch_emit.ask_compose import _body_components

    body = [
        "  let _writes = [" + ",".join(['"a/b.py"'] * 10) + "];",
        "  const _reviseNoteItems = [{ id: 'N1', item: 'x' }];\n  const _reviseRowItems = [];",
        f"  const {EM_BRIEF_VAR} = 'brief';",
        "  const small = 1;",
    ]
    sizes = dict(_body_components("meta", body))
    assert set(sizes) == {
        "meta block", "carried writes list", "carried revise checklist", "carried em brief", "other body lines",
        "other body lines: declarations",
    }
    assert sizes["other body lines"] == len("  const small = 1;")
    assert sizes["other body lines: declarations"] == sizes["other body lines"]
    assert sizes["carried writes list"] > sizes["carried em brief"]


def test_over_cap_refusal_names_the_largest_carried_component_not_the_pool() -> None:
    from coordinator_core.ops.dispatch_emit.ask_compose import _body_components

    body = ["  let _writes = [" + ",".join(['"a/b.py"'] * 500) + "];", "  const small = 1;"]
    msg = cap_refusal(600000, 524288, _body_components("meta", body))
    assert "largest inlined component carried writes list" in msg
    assert "other body lines" not in msg


def test_a_line_that_is_not_carried_context_still_pools_or_names_by_size() -> None:
    from coordinator_core.ops.dispatch_emit.ask_compose import _body_components

    body = ["  const big = '" + "x" * 5000 + "';", "  const small = 1;"]
    names = {n for n, _ in _body_components("meta", body)}
    assert "const big = '" + "x" * 47 in names
    assert "other body lines" in names and not any(n.startswith("carried ") for n in names)


def test_pool_source_classifies_each_body_line_kind() -> None:
    from coordinator_core.ops.dispatch_emit.compose_size import pool_source

    assert pool_source("      try { await agent((_EM_BRIEF + _readStagedPrompt('p-1') + x), o); } catch (e) {}") == "staged-prompt reads"
    assert pool_source("  async function _gateHeldRetry(_call) {") == "functions"
    assert pool_source("  const _resolve = async () => {") == "functions"
    assert pool_source("  if (!_halted) {") == "control flow"
    assert pool_source("  let _a = 1;") == "declarations"
    assert pool_source("  return x;") == "other"


def test_a_refusal_naming_the_pool_lists_its_sources_largest_first() -> None:
    from coordinator_core.ops.dispatch_emit.ask_compose import _body_components

    body = ["  if (a) {" + "x" * 300 + "}"] * 3 + ["  let _a = '" + "y" * 100 + "';"]
    msg = cap_refusal(600000, 524288, _body_components("meta", body))
    assert "largest inlined component other body lines" in msg
    assert msg.index("control flow") < msg.index("declarations")
    assert "by source: control flow (" in msg


def test_a_pool_source_is_never_named_the_largest_component() -> None:
    msg = cap_refusal(10, 5, [("other body lines: control flow", 900), ("other body lines", 900), ("meta block", 3)])
    assert "largest inlined component other body lines (900 bytes)" in msg
    assert "largest inlined component other body lines: control flow" not in msg


def test_cap_refusal_without_components_still_states_the_cap() -> None:
    assert cap_refusal(7, 5, []).endswith("5-byte cap: 7 bytes")


def test_ask_script_ceiling_is_ninety_percent_and_below_the_runner_cap() -> None:
    from coordinator_core.ops.dispatch_emit import emit
    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES

    assert ASK_SCRIPT_CEILING_BYTES == 471859
    assert ASK_SCRIPT_CEILING_BYTES < emit._WORKFLOW_SCRIPT_BYTE_CAP


def test_probe_counts_successful_compose_in_utf8_bytes() -> None:
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
    from coordinator_core.ops.dispatch_emit.compose_size_probe import compose_bytes

    script = "const data = 'é';"
    delivered_bytes = len(deliver_script(script).encode("utf-8"))
    assert compose_bytes(lambda: script) == {"total": delivered_bytes, "refused": False}

def test_probe_prints_json_and_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    import pytest

    from coordinator_core.ops.dispatch_emit import compose_size_probe
    from coordinator_core.warm.caller_context import resolve_caller_context

    if not resolve_caller_context().plugin_root:
        pytest.skip("plugin root does not resolve")
    assert compose_size_probe.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total"] > 0 and out["components"] and "pm_turns_mention_lines" in out
