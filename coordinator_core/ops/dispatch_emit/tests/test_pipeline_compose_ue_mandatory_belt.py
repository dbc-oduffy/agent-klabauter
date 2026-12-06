"""resolve_research_belts and the research-route composers: a UE-declared repo at M or above composes the gate legs with no provider."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.dispatch_emit import pipeline_compose as pc
from coordinator_core.ops.dispatch_emit import research_belts as rb
from coordinator_core.ops.dispatch_emit import ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.pipeline_compose import (
    ResearchBelts,
    compose_chain_parts,
    compose_chain_script,
    compose_pipeline_script,
    resolve_research_belts,
)
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose_research_belts import (
    CLOSE,
    KW,
    UE,
    _Defs,
    _decl,
    _plugin,
    _repo,
    _segment,
)


class _NoDefs:
    def get(self, _agent_type: str):
        return None


def _resolve(monkeypatch: pytest.MonkeyPatch, *, ue: bool, tshirt: str | None) -> ResearchBelts | None:
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: ue)
    monkeypatch.setattr(rb, "declared_ue", lambda _root: ue)
    return resolve_research_belts("/repo", sizing_rel="s.yaml", tshirt=tshirt, writes=["a"], roots=[], defs=_NoDefs())


def test_ue_repo_at_m_with_no_provider_resolves_no_in_script_belt(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _resolve(monkeypatch, ue=True, tshirt="M") is None


def test_non_ue_repo_with_no_provider_resolves_none(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _resolve(monkeypatch, ue=False, tshirt="M") is None


def test_ue_repo_below_m_resolves_none(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _resolve(monkeypatch, ue=True, tshirt="S") is None


def test_an_unknown_size_in_a_ue_repo_with_no_provider_resolves_no_in_script_belt(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _resolve(monkeypatch, ue=True, tshirt=None) is None


def test_the_scripts_of_a_provider_less_mandatory_belt_carry_no_gate_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    belts = _resolve(monkeypatch, ue=True, tshirt="M")
    chain = compose_chain_script([_segment()], next_action=CLOSE, belts=belts, **KW)
    single = compose_pipeline_script(*_segment(), belts=belts, **KW)
    for script in (chain, single):
        assert "_beltLeg(" not in script and "research_belt: _beltReport" not in script and "tshirt:" not in script


def test_mandatory_research_legs_use_each_plugin_declaration(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path, "test-belt", **{
        "pre-planning-stage.json": _decl("test-belt", "planner", "XL", [UE]),
        "end-of-run-research-check.json": _decl(
            "test-belt", "aligner", "L", [UE],
            schema="plugin-end-of-run-research-check", aligns_against="research-found-material",
        ),
    })
    monkeypatch.setattr(rb, "installed_plugin_roots", lambda: [plugin])
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.agent_route._Definitions",
        lambda: _Defs({"test-belt:planner": {"model": "sonnet"}, "test-belt:aligner": {"model": "sonnet"}}),
    )
    rag_root = _repo(tmp_path, declared_ue=True)
    belts = emit_op._research_belts_for(
        rag_root, sizing_rel="s.yaml", tshirt="M", ask_text="Research the sizing", writes=["Source/Example.cpp"],
    )
    script = compose_pipeline_script(*_segment(), rag_root=rag_root.as_posix(), belts=belts, **KW)
    assert "_beltLeg('pre-planning', [{ plugin: 'test-belt', agent_type: 'test-belt:planner'" in script
    assert "_beltLeg('end-of-run', [{ plugin: 'test-belt', agent_type: 'test-belt:aligner'" in script


def test_a_research_run_resolves_providers_repo_wide_despite_scratch_only_writes(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path, "test-belt", **{
        "pre-planning-stage.json": _decl("test-belt", "planner", "M", [UE]),
    })
    monkeypatch.setattr(rb, "installed_plugin_roots", lambda: [plugin])
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.agent_route._Definitions",
        lambda: _Defs({"test-belt:planner": {"model": "sonnet"}}),
    )
    rag_root = _repo(tmp_path, declared_ue=True)
    scratch = emit_op._research_belts_for(
        rag_root, sizing_rel="s.yaml", tshirt="M", ask_text="Research the sizing", writes=["state/scratch/run"],
    )
    assert [p["plugin"] for p in scratch.pre] == ["test-belt"]
    plan_run = resolve_research_belts(
        rag_root.as_posix(), sizing_rel="s.yaml", tshirt="M", writes=["scripts/a.py"], research=False,
    )
    assert plan_run is not None and [p["plugin"] for p in plan_run.pre] == ["test-belt"]


def test_a_mandatory_slot_at_m_selects_the_declared_reviewer_for_docs_only_writes_and_s_selects_none(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path, "test-belt", **{
        "pre-planning-stage.json": _decl("test-belt", "planner", "M", [UE]),
    })
    monkeypatch.setattr(rb, "installed_plugin_roots", lambda: [plugin])
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.agent_route._Definitions",
        lambda: _Defs({"test-belt:planner": {"model": "sonnet"}}),
    )
    rag_root = _repo(tmp_path, declared_ue=True)
    for research in (True, False):
        m_run = resolve_research_belts(
            rag_root.as_posix(), sizing_rel="s.yaml", tshirt="M", writes=["docs/a.md"], research=research,
        )
        assert m_run is not None and [p["plugin"] for p in m_run.pre] == ["test-belt"], research
    s_run = resolve_research_belts(
        rag_root.as_posix(), sizing_rel="s.yaml", tshirt="S", writes=["docs/a.md"], research=False,
    )
    assert s_run is None or s_run.pre == ()


def test_a_non_ue_belt_free_script_is_byte_identical_to_the_no_belt_script(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(rb, "installed_plugin_roots", lambda: [])
    rag_root = _repo(tmp_path, declared_ue=False)
    belts = emit_op._research_belts_for(
        rag_root, sizing_rel="s.yaml", tshirt="M", ask_text="Research the sizing", writes=["docs/notes.md"],
    )
    segments = [_segment()]
    kwargs = {**KW, "rag_root": rag_root.as_posix(), "next_action": CLOSE}
    plain = compose_chain_script(segments, **kwargs)
    assert compose_chain_script(segments, belts=belts, **kwargs) == plain
    assert compose_chain_script(segments, belts=ResearchBelts(), **kwargs) == plain
    assert "_beltLeg" not in plain
