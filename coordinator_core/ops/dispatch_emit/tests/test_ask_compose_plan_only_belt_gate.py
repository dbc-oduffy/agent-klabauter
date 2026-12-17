"""A stop_after=plan composed script merges the pre-planning corpus basis through dispatch.research_belt_gate before plan-blitz."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, research_belts
from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_PLAN
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _STUB_KW, _plugin

_GATE_CALL = "engineOp('dispatch.research_belt_gate'"


def _compose(monkeypatch: pytest.MonkeyPatch, roots: list[Path], *, stop_after: str | None) -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    return ask_compose.compose_ask_script(
        repo_root="REPO", prompt="wire the grapple hook", sizing_rel=None, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False, staged_out={},
        stop_after=stop_after, **_STUB_KW,
    )


def test_a_plan_only_script_merges_the_pre_planning_basis_after_the_belt_leg_and_before_plan_blitz(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", end=False)], stop_after=STOP_AFTER_PLAN)
    assert script.count(_GATE_CALL) == 1
    gate = script.index(_GATE_CALL)
    belt_leg = script.index("await _beltLeg('pre-planning'")
    blitz_calls = [i for tok in ("_blitzCall(", "planBlitz({ mode: 'single'") if (i := script.find(tok, belt_leg)) != -1]
    assert blitz_calls, "no plan-blitz call follows the pre-planning belt leg"
    assert belt_leg < gate < min(blitz_calls)
    call = script[gate:script.index("\n", gate)]
    assert "slot: 'pre-planning'" in call and "alpha-plug:scout" in call and "run_id:" in call


def test_a_plan_only_script_without_pre_planning_providers_carries_no_merge_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", pre=False, end=False)], stop_after=STOP_AFTER_PLAN)
    assert _GATE_CALL not in script


def test_a_staging_script_leaves_the_merge_to_ask_stage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", end=False)], stop_after=None)
    script = "".join(script.split())
    gate_call = "".join(_GATE_CALL.split())
    assert "_beltMerge" not in script
    assert script.count(gate_call) == 1
    assert "publish_staged:true" in script[script.index(gate_call):][:600]


def test_a_plan_only_script_never_publishes_staged_bases(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", end=False)], stop_after=STOP_AFTER_PLAN)
    assert "publish_staged" not in script
