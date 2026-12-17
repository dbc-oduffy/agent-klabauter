"""A staging composed ask script carries no in-script research-belt gate: no engine-op call, no agent relay, no headless fold.
The gate runs inside dispatch.ask_stage and dispatch.land_run; only a stop_after=plan script, which never stages, merges
the pre-planning basis in-script (test_ask_compose_plan_only_belt_gate.py). A checker that returns with no file at the declared
path still halts output_missing naming that path."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    ask_compose, emit, research_belt_gate_op as gate, research_belt_legs as legs, research_belts, ue_mandatory_belt,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _STUB_KW, _plugin

_GATE_TOKENS = (
    "_beltGate", "_beltRead", "_beltResearch", "relay_unparseable", "engine_op_unavailable",
    "research-belt-gate", "_BELT_GATE_NO_RELAY",
)
_PUBLISH = "engineOp('dispatch.research_belt_gate'"


def _compose(monkeypatch: pytest.MonkeyPatch, roots: list[Path], *, ue: bool) -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: ue)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    kw = dict(
        repo_root="REPO", prompt="wire the grapple hook", sizing_rel=None, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False,
    )
    try:
        return ask_compose.compose_ask_script(**kw)
    except (ask_compose.AskComposeRefused, Exception):
        return ask_compose.compose_ask_script(**kw, **_STUB_KW)


@pytest.fixture(autouse=True)
def _uncapped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)


def test_a_composed_script_with_belt_providers_runs_them_natively_and_has_no_gate_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug")], ue=False)
    assert "_beltLeg('pre-planning'" in script and "_beltLeg('end-of-run'" in script
    assert "alpha-plug:scout" in script and "alpha-plug:checker" in script
    for token in _GATE_TOKENS:
        assert token not in script, token


def test_a_staging_script_publishes_staged_bases_before_plan_blitz_and_never_halts_on_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug")], ue=False)
    script = "".join(script.split())
    publish = "".join(_PUBLISH.split())
    assert script.count(publish) == 1
    at = script.index(publish)
    assert "publish_staged:true" in script[at : at + 600]
    assert "slot:'pre-planning'" in script[at : at + 300]
    assert at < script.index("awaitplanBlitz(")
    start = script.rindex("if(!_halted&&_runId", 0, at)
    block = script[start : script.index("catch(e)", at)]
    block += script[script.index("catch(e)", at) : script.index("}}", script.index("catch(e)", at)) + 2]
    assert "_halted=" not in block and "halted:" not in block
    assert "tshirt" not in block and "writes:" not in block


def test_a_script_without_pre_planning_providers_emits_no_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, [], ue=False)
    assert _PUBLISH not in script


def test_the_composer_has_no_gate_relay_fold() -> None:
    assert not hasattr(ask_compose, "_fold_belt_gate_relay")
    assert not hasattr(ask_compose, "_BELT_GATE_NO_RELAY_JS")
    assert not hasattr(legs, "_RELAY_AGENT_TYPE")


def test_a_checker_that_returns_without_writing_the_declared_file_degrades_to_found_missing_at_that_path(tmp_path: Path) -> None:
    run, sizing = "warp-2026-12-02-belt-bbbbbb", "state/sizings/2026-12/s.yaml"
    wrong = tmp_path / "state" / "warp" / run / "pre-planning" / "elsewhere"
    wrong.mkdir(parents=True)
    (wrong / "research-found-material.json").write_text("{}")
    out = gate._handler(
        {"run_id": run, "slot": "pre-planning", "sizing": sizing,
         "providers": [{"plugin": "game-dev", "agent_type": "game-dev:ue-corpus-checker", "missing": False}]},
        repo_root=tmp_path,
    )
    assert out["verdict"] == "ok" and out["cause"] != "output_missing"
    assert [(s["plugin"], s["cause"]) for s in out["skipped"]] == [("game-dev", "found_missing")]
