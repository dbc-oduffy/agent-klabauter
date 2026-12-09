"""research_eligibility: the shared predicate, and segments_for's refusal built on it."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import research_eligibility as elig
from coordinator_core.ops.dispatch_emit import research_emit as re_
from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused, ResearchRouteIneligible

ROUTE = {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"}
WEB_ONLY = {"value_class": "scouts", "sources": ["web"], "appetite": "large"}
REPO_ONLY = {"value_class": "scouts", "sources": ["repo"], "appetite": "small"}


@pytest.fixture
def ue(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(elig._ue_route, "route_for", lambda root, **k: dict(ROUTE))
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: dict(ROUTE))


@pytest.fixture
def plain(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(elig._ue_route, "route_for", lambda root, **k: None)
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: None)


def test_eligible_pipelines_drops_web_only_in_ue() -> None:
    shape = {"pipelines": ["web", "scouts"]}
    assert elig.eligible_pipelines(shape, ROUTE) == ["scouts"]
    assert elig.eligible_pipelines(shape, None) == ["web", "scouts"]


def test_ue_web_only_is_ineligible_with_fallback(ue, tmp_path: Path) -> None:
    out = elig.research_eligibility(tmp_path, WEB_ONLY)
    assert out["eligible"] is False
    assert out["pipelines"] == []
    assert out["dropped"] == ["web"]
    assert out["reason"] == elig.NO_PIPELINE_REASON
    assert out["fallback_route"] == elig.FALLBACK_ROUTE


def test_ue_repo_sourced_stays_eligible(ue, tmp_path: Path) -> None:
    out = elig.research_eligibility(tmp_path, REPO_ONLY)
    assert out["eligible"] is True and out["fallback_route"] is None and out["reason"] == ""
    assert out["pipelines"]


def test_non_ue_web_only_is_eligible(plain, tmp_path: Path) -> None:
    out = elig.research_eligibility(tmp_path, WEB_ONLY)
    assert out["eligible"] is True and "web" in out["pipelines"] and out["dropped"] == []


def test_segments_for_refuses_with_the_eligible_route(ue) -> None:
    shape = {"tier": "corpus", "reason": "t", "pipelines": ["web"], "flags": {}}
    with pytest.raises(ResearchRouteIneligible) as info:
        re_.segments_for(shape, brief_rel="b.md", scratch_rel="s", ue_route=ROUTE)
    assert info.value.eligible_route == elig.FALLBACK_ROUTE
    assert info.value.reasons == [elig.NO_PIPELINE_REASON]
    assert isinstance(info.value, PipelineEmitRefused)


def test_segments_for_still_emits_when_a_pipeline_remains(ue) -> None:
    shape = {"tier": "corpus", "reason": "t", "pipelines": ["web", "scouts"], "flags": {}}
    segs = re_.segments_for(shape, brief_rel="b.md", scratch_rel="s", ue_route=ROUTE)
    assert [name for name, _ in segs] == ["scouts"]
