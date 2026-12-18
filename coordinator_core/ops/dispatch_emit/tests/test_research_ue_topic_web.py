"""A UE repo keeps the web pipeline for every topic; the scout default target keys on the topic being Unreal territory."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import research_emit as re_
from coordinator_core.ops.dispatch_emit import ue_research_route as ue_route_module

ROUTE = {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"}
HAIR = (
    "Research fine-grained hair sub-type labelling from single photos, feeding hsvc-02 "
    "(example-game-workbench-repo, indexed into the ue-addon research band). Use the internet, OSS repos and NotebookLM."
)
UE = "Research how Niagara GPU emitters interact with Lumen reflections in UE5."


@pytest.fixture
def ue(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: dict(ROUTE))


def test_segments_for_keeps_web_with_the_ue_route(ue) -> None:
    shape = {"tier": "corpus", "reason": "t", "pipelines": ["web", "repo"], "flags": {}}
    segs = re_.segments_for(shape, brief_rel="b.md", scratch_rel="s", ue_route=ROUTE)
    assert [n for n, _ in segs] == ["web", "repo"]


def test_segments_for_composes_a_web_only_block_for_a_ue_repo(ue) -> None:
    shape = {"tier": "corpus", "reason": "t", "pipelines": ["web"], "flags": {}}
    assert [n for n, _ in re_.segments_for(shape, brief_rel="b.md", scratch_rel="s", ue_route=ROUTE)] == ["web"]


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
    assert _default_target({"text": UE, "target": "web"}, tmp_path) == "unreal"  # first target; web follows
