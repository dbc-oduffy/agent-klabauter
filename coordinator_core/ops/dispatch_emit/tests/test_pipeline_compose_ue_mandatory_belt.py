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


def test_ue_repo_at_m_resolves_an_active_belt_with_no_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    belts = _resolve(monkeypatch, ue=True, tshirt="M")
    assert belts is not None and belts.active and belts.mandatory
    assert not belts.pre and not belts.end and belts.tshirt == "M"


def test_non_ue_repo_with_no_provider_resolves_none(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _resolve(monkeypatch, ue=False, tshirt="M") is None


def test_ue_repo_below_m_resolves_none(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _resolve(monkeypatch, ue=True, tshirt="S") is None


def test_an_unknown_size_in_a_ue_repo_is_mandatory(monkeypatch: pytest.MonkeyPatch) -> None:
    belts = _resolve(monkeypatch, ue=True, tshirt=None)
    assert belts is not None and belts.mandatory and belts.tshirt_js == "null"


def test_the_chain_script_calls_the_gate_for_both_slots_once_with_the_tshirt(monkeypatch: pytest.MonkeyPatch) -> None:
    belts = _resolve(monkeypatch, ue=True, tshirt="M")
    script = compose_chain_script([_segment()], next_action=CLOSE, belts=belts, **KW)
    assert script.count("_beltLeg('pre-planning', []") == 1 and script.count("_beltLeg('end-of-run', []") == 1
    assert script.count("tshirt: 'M'") == 2 or script.count('tshirt: "M"') == 2
    assert script.index("_beltLeg('pre-planning'") < script.index("const pre = {};") < script.index("_beltLeg('end-of-run'")
    assert "if (_halted) return { ..._halted, results: [], research_belt: _beltReport };" in script


def test_the_single_segment_script_carries_the_same_legs(monkeypatch: pytest.MonkeyPatch) -> None:
    belts = _resolve(monkeypatch, ue=True, tshirt="L")
    script = compose_pipeline_script(*_segment(), belts=belts, **KW)
    assert "_beltLeg('pre-planning', []" in script and "_beltLeg('end-of-run', []" in script


def test_research_caller_carries_mandatory_gate_through_each_chain_shape(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "installed_plugin_roots", lambda: [])
    rag_root = _repo(tmp_path, declared_ue=True)
    belts = emit_op._research_belts_for(
        rag_root, sizing_rel="s.yaml", tshirt="M", ask_text="Research the sizing", writes=["docs/notes.md"],
    )
    segments = [_segment("alpha"), _segment("beta"), _segment("gamma")]
    kwargs = {**KW, "rag_root": rag_root.as_posix(), "belts": belts}
    pre = "await _beltLeg('pre-planning', []"
    end = "await _beltLeg('end-of-run', []"
    script = compose_chain_script(segments, next_action=CLOSE, **kwargs)
    assert script.count(pre) == script.count(end) == 1

    monkeypatch.setattr(pc, "WORKFLOW_SCRIPT_CAP_BYTES", len(script.encode("utf-8")) - 1)
    parts = compose_chain_parts(segments, next_action=CLOSE, **kwargs)
    assert len(parts) == 3
    assert all(part.script.count(pre) == 1 for part in parts)
    assert ["research: true, spawn: true" in part.script for part in parts] == [True, False, False]
    assert ["research: true, spawn: false" in part.script for part in parts] == [False, True, True]
    assert [part.script.count(end) for part in parts] == [0, 0, 1]
    assert parts[-1].script.index(end) < parts[-1].script.index("await closeInRun(")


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
