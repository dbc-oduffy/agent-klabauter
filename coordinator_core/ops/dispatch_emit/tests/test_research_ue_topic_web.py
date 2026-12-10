"""The UE no-web rule keys on the research topic being Unreal territory, not on the repo being a UE repo."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import research_eligibility as elig
from coordinator_core.ops.dispatch_emit import research_emit as re_
from coordinator_core.ops.dispatch_emit import ue_research_route as ue_route_module
from coordinator_core.ops.dispatch_emit.pipeline_contract import ResearchRouteIneligible

ROUTE = {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"}
HAIR = (
    "Research fine-grained hair sub-type labelling from single photos, feeding hsvc-02 "
    "(example-game-workbench-repo, indexed into the ue-addon research band). Use the internet, OSS repos and NotebookLM."
)
UE = "Research how Niagara GPU emitters interact with Lumen reflections in UE5."
WEB = {"value_class": "corpus", "sources": ["web"], "appetite": "medium"}
WEB_REPO = {"value_class": "corpus", "sources": ["web", "repo"], "appetite": "medium"}


@pytest.fixture
def ue(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(elig._ue_route, "route_for", lambda root, **k: dict(ROUTE))
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: dict(ROUTE))


@pytest.mark.parametrize("research", [WEB, WEB_REPO])
def test_non_ue_topic_keeps_web_in_a_ue_repo(ue, tmp_path: Path, research: dict) -> None:
    out = elig.research_eligibility(tmp_path, research, HAIR)
    assert out["eligible"] is True and "web" in out["pipelines"] and out["dropped"] == []


def test_ue_topic_still_drops_web(ue, tmp_path: Path) -> None:
    assert elig.research_eligibility(tmp_path, WEB, UE)["eligible"] is False
    both = elig.research_eligibility(tmp_path, WEB_REPO, UE)
    assert both["dropped"] == ["web"] and "web" not in both["pipelines"]


def test_no_topic_text_stays_restricted(ue, tmp_path: Path) -> None:
    assert elig.research_eligibility(tmp_path, WEB)["eligible"] is False


def test_segments_for_composes_web_for_a_non_ue_topic(ue) -> None:
    shape = {"tier": "corpus", "reason": "t", "pipelines": ["web", "repo"], "flags": {}}
    segs = re_.segments_for(shape, brief_rel="b.md", scratch_rel="s", ue_route=ROUTE, topic=HAIR)
    assert [n for n, _ in segs][0] == "web"


def test_segments_for_refuses_web_only_for_a_ue_topic(ue) -> None:
    shape = {"tier": "corpus", "reason": "t", "pipelines": ["web"], "flags": {}}
    with pytest.raises(ResearchRouteIneligible):
        re_.segments_for(shape, brief_rel="b.md", scratch_rel="s", ue_route=ROUTE, topic=UE)


def test_topic_classifier_ignores_hyphenated_identifiers() -> None:
    assert ue_route_module.topic_is_ue(HAIR) is False
    assert ue_route_module.topic_is_ue(UE) is True
    assert ue_route_module.topic_is_ue("Compare the Unreal Engine and Unity render paths") is True
    assert ue_route_module.topic_is_ue("unreal-engine plugin layout") is True


def _default_target(question: object, tmp_path: Path) -> str:
    (out,) = re_.normalize_scout_questions(tmp_path, [question])
    return out["targets"][0]["target"]


def test_scout_default_target_is_web_for_a_non_ue_topic(ue, tmp_path: Path) -> None:
    assert _default_target(HAIR, tmp_path) == "web"
    assert _default_target({"text": HAIR, "target": "web"}, tmp_path) == "web"


def test_scout_default_target_stays_unreal_for_ue_and_empty_topics(ue, tmp_path: Path) -> None:
    assert _default_target(UE, tmp_path) == "unreal"
    assert _default_target("", tmp_path) == "unreal"
    assert _default_target({"text": UE, "target": "web"}, tmp_path) == "unreal"
