"""Bug-blitz workers carry the example-retrieval-repo mandate in a UE repo; the roadmap-blitz script composes the mandatory belt."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import research_belts, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.ask_roadmap import ROADMAP_STAGE_FN, compose_roadmap_script
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _plugin
from coordinator_core.ops.dispatch_emit.tests.test_queue_emit import _emit


def _ue(monkeypatch: pytest.MonkeyPatch, value: bool) -> None:
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _r: value)
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [])


def test_a_ue_repo_grind_script_tells_every_worker_it_must_use_example_retrieval_repo(tmp_path: Path, monkeypatch) -> None:
    _ue(monkeypatch, True)
    script = _emit(tmp_path).script
    assert ue_mandatory_belt.RAG_MANDATE[:60] in script
    assert "const PREAMBLE =" in script


def test_a_non_ue_repo_grind_script_carries_no_mandate(tmp_path: Path, monkeypatch) -> None:
    _ue(monkeypatch, False)
    assert ue_mandatory_belt.RAG_MANDATE[:60] not in _emit(tmp_path).script


def test_the_mandate_is_added_once_and_keeps_an_existing_preamble() -> None:
    twice = ue_mandatory_belt.RAG_MANDATE
    out = ue_mandatory_belt.with_rag_mandate("posture", None)
    assert out == "posture"
    assert ue_mandatory_belt.with_rag_mandate(twice, None) == twice


def _roadmap() -> str:
    return compose_roadmap_script(
        repo_root="/repo", sizing_rel="state/sizings/x.yaml", run_id="run-1", interaction_mode=None,
        roadmap_text="stub", plan_blitz_fn="  async function planBlitz() { return {}; }",
        plan_blitz_phases=[], plan_blitz_args=None,
        wrap_roadmap=lambda _t: (f"  async function {ROADMAP_STAGE_FN}() {{ return {{}}; }}", []),
    )


def test_a_ue_repo_roadmap_script_composes_both_belt_legs_around_the_stage(tmp_path: Path, monkeypatch) -> None:
    _ue(monkeypatch, True)
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug")])
    monkeypatch.setattr(research_belts, "trigger_fires", lambda *_a, **_k: True)
    script = _roadmap()
    pre, end = script.index("_beltLeg('pre-planning', "), script.index("_beltLeg('end-of-run', ")
    assert script.index("const _gate = {") < pre < script.index("phase('roadmap-blitz')") < end
    assert script.count('"owed": true') == 2, "each leg is kept at size M and above"
    assert "research_belt: _beltReport" in script


def test_a_ue_roadmap_script_without_a_declared_provider_leaves_the_verdict_to_the_landing(monkeypatch) -> None:
    """`land_run` judges the missing declaration; the script carries no leg for it."""
    _ue(monkeypatch, True)
    assert "_belt" not in _roadmap()


def test_a_non_ue_roadmap_script_composes_no_belt(monkeypatch) -> None:
    _ue(monkeypatch, False)
    assert "_belt" not in _roadmap()
