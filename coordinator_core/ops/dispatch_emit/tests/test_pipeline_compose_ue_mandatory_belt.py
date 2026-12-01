"""resolve_research_belts and the research-route composers: a UE-declared repo at M or above composes the gate legs with no provider."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import research_belts as rb
from coordinator_core.ops.dispatch_emit import ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.pipeline_compose import (
    ResearchBelts,
    compose_chain_script,
    compose_pipeline_script,
    resolve_research_belts,
)
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose_research_belts import CLOSE, KW, _segment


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


def test_a_non_ue_belt_free_script_is_byte_identical_to_the_no_belt_script() -> None:
    segments = [_segment()]
    plain = compose_chain_script(segments, next_action=CLOSE, **KW)
    assert compose_chain_script(segments, next_action=CLOSE, belts=ResearchBelts(), **KW) == plain
    assert "_beltLeg" not in plain
