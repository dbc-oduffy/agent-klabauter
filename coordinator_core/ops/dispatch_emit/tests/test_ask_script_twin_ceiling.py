"""Every composed ask base arm and the staged twin of a launcher child stay at or under the shared byte ceiling.

Arms are measured through `ask_script_bytes_probe` on the production inputs: hoisting on, the `staged_out` sink,
the installed plan-blitz, the runner cap lifted only to measure. Twins are left by `ask_stage._handler` over an
8-row manifest of at least 22 KB (the e56ee1 shape) and one of at least 35 KB (the c3fbf1 shape).
The ceiling is imported, never restated: the bar is `compose_size.ASK_SCRIPT_CEILING_BYTES`.
"""

from __future__ import annotations

import pytest

from coordinator_core.benchmarks import ask_script_bytes_probe as probe
from coordinator_core.ops.dispatch_emit import emit, reply_sidecar
from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT, _padded_plan_blitz_text

_RUNNER_CAP = 524288


@pytest.fixture(scope="module")
def measured() -> dict:
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    with pytest.MonkeyPatch.context() as mp:
        probe._fixture_stack(mp, _PLUGIN_ROOT)
        arms = probe.ceiling_table(_padded_plan_blitz_text())["arms"]
    arms["standalone_m_plus"] = probe.standalone_m_plus(_PLUGIN_ROOT)
    return {"arms": arms, "twins": probe.twin_table(_PLUGIN_ROOT)}


def _assert_within_ceiling(label: str, total: int) -> None:
    assert total <= ASK_SCRIPT_CEILING_BYTES, f"{label} is {total} bytes; ceiling {ASK_SCRIPT_CEILING_BYTES}, over by {total - ASK_SCRIPT_CEILING_BYTES}"


def test_the_runner_cap_the_reader_cap_and_the_ceiling_are_unchanged() -> None:
    assert emit._WORKFLOW_SCRIPT_BYTE_CAP == _RUNNER_CAP
    assert reply_sidecar.READER_MAX_BYTES == _RUNNER_CAP
    assert ASK_SCRIPT_CEILING_BYTES == int(0.90 * _RUNNER_CAP)


@pytest.mark.parametrize("arm", ["bare", "relayed", "m_plus_parent", "m_plus_chain_child", "m_plus_em_brief", "standalone_m_plus"])
def test_every_base_arm_is_at_most_the_ceiling(measured: dict, arm: str) -> None:
    _assert_within_ceiling(arm, measured["arms"][arm]["total"])


@pytest.mark.parametrize("shape", sorted(probe.TWIN_SHAPES))
def test_the_staged_twin_is_at_most_the_ceiling(measured: dict, shape: str) -> None:
    row = measured["twins"][shape]
    assert row["manifest_bytes"] >= probe.TWIN_SHAPES[shape][1]
    _assert_within_ceiling(f"{shape} twin (base {row['base_bytes']}, manifest {row['manifest_bytes']})", row["total"])


def test_the_standalone_arm_is_below_the_b8ceb0_base_yet_still_a_full_script(measured: dict) -> None:
    row = measured["arms"]["standalone_m_plus"]
    assert row["delta_from_reference"] < 0, f"standalone arm is {row['total']} bytes, not below the b8ceb0 base {probe.STANDALONE_M_PLUS_REFERENCE_BYTES}"
    assert row["total"] >= 0.75 * probe.STANDALONE_M_PLUS_REFERENCE_BYTES, f"standalone arm is {row['total']} bytes: the probe no longer composes a full script"
