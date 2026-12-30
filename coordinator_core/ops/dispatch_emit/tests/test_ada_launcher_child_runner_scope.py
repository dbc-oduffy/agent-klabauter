"""The Ada launcher_child carry composes under the runner scope its carried `headless_runner` names."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import compose_size_probe as probe
from coordinator_core.ops.dispatch_emit import emit, interpreter_pin, op
from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES

FIXTURE = Path(__file__).parent / "fixtures" / "ada_46908f"
CARRY_ID = "defer-5e0d6b6dae07"
OWNER = "ask-20261203T210713-8b6792"


@pytest.fixture(scope="module")
def measured(tmp_path_factory) -> dict:
    with pytest.MonkeyPatch.context() as mp:
        # trap: a module's fixture runs before each test gets a home of its own.
        mp.setattr(interpreter_pin, "_capability_cache_path", lambda: tmp_path_factory.getbasetemp() / "capable.json")
        return probe.measure_ada_launcher_child(str(FIXTURE))


def test_fixture_carry_has_no_headless_runner() -> None:
    carry = json.loads((FIXTURE / "defer-5e0d6b6dae07.carry.json").read_text(encoding="utf-8"))
    assert carry["launcher_child"] is True
    assert "headless_runner" not in carry and "ask_source" not in carry


def test_unbound_shape_fits_under_the_ceiling_in_both_scopes(measured: dict) -> None:
    unbound = measured["unbound"]
    assert unbound["bytes"] <= ASK_SCRIPT_CEILING_BYTES
    assert unbound["tool_accepted"] is True and unbound["headless_accepted"] is True
    assert unbound["tool_cap"] == emit._WORKFLOW_SCRIPT_BYTE_CAP


def test_bound_shape_is_the_roadmap_arm_and_keeps_headless_runner(measured: dict) -> None:
    bound = measured["bound"]
    assert bound["arm"] == "roadmap"
    assert bound["headless_runner"] is True
    assert bound["cap"] is None and bound["accepted"] is True


def test_bound_acceptance_is_judged_against_the_real_cap(measured: dict) -> None:
    bound = measured["bound"]
    assert bound["tool_cap"] == emit._WORKFLOW_SCRIPT_BYTE_CAP
    assert bound["tool_accepted"] is (bound["bytes"] <= emit._WORKFLOW_SCRIPT_BYTE_CAP)


def test_tool_scope_refuses_one_byte_over_the_cap_and_headless_does_not() -> None:
    cap = emit._WORKFLOW_SCRIPT_BYTE_CAP
    assert probe.runner_scope_accepts(cap, False) == (True, cap)
    assert probe.runner_scope_accepts(cap + 1, False) == (False, cap)
    assert probe.runner_scope_accepts(cap + 1, True)[0] is True


def _round_trip(tmp_path: Path, headless_runner) -> dict:
    owner_dir = tmp_path / "state" / "warp" / OWNER
    owner_dir.mkdir(parents=True)
    params = {
        "target_root": tmp_path.as_posix(),
        "launcher_child": True,
        "ask_brief_file": "scratch/warp/defer-brief-0306c3b2ed1b.md",
        "em_context_digest": "d" * 64,
    }
    if headless_runner is not None:
        params["headless_runner"] = headless_runner
    op._bind_chain_carry(params, {"run_id": OWNER, "fire_args": {"repoRoot": tmp_path.as_posix()}}, CARRY_ID)
    return op._prepare_chain_carry({"target_root": tmp_path.as_posix()}, {"id": CARRY_ID, "owner": OWNER})


def test_carry_round_trips_a_positive_headless_runner(tmp_path: Path) -> None:
    prepared = _round_trip(tmp_path, True)
    assert prepared["headless_runner"] is True
    assert prepared["launcher_child"] is True


@pytest.mark.parametrize("value", [None, False])
def test_absent_or_false_headless_runner_keeps_the_tool_cap(tmp_path: Path, value) -> None:
    prepared = _round_trip(tmp_path, value)
    assert prepared.get("headless_runner") is not True
    token = emit._HEADLESS_RUNNER.set(prepared.get("headless_runner") is True)
    try:
        assert emit.runner_byte_cap() == emit._WORKFLOW_SCRIPT_BYTE_CAP
    finally:
        emit._HEADLESS_RUNNER.reset(token)
