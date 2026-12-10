"""research route in a UE-declared repo: ue-addon scout target, no web pipeline, no web brief; non-UE unchanged."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops import _research_contract as rc
from coordinator_core.ops.dispatch_emit import research_emit as re_
from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

ROUTE = {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"}
SHAPE_WEB: rc.ShapeResult = {"tier": "corpus", "reason": "t", "pipelines": ["web", "scouts"], "flags": {}}  # type: ignore[typeddict-item]
SHAPE_DEEP: rc.ShapeResult = {"tier": "unblock", "reason": "t", "pipelines": ["unblock"], "flags": {}}  # type: ignore[typeddict-item]
SHAPE_WEB_ONLY: rc.ShapeResult = {"tier": "corpus", "reason": "t", "pipelines": ["web"], "flags": {}}  # type: ignore[typeddict-item]


def _seg(shape, **kw):
    return re_.segments_for(shape, brief_rel="b.md", scratch_rel="s", **kw)


@pytest.fixture
def ue(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: dict(ROUTE))


@pytest.fixture
def ue_unroutable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: "UE repo research cannot route: plugin x declares no provider")


@pytest.fixture
def plain(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(re_._ue_route, "route_for", lambda root, **k: None)


def test_ue_default_scout_target_is_the_addon_route(ue, tmp_path: Path) -> None:
    out = re_.normalize_scout_questions(tmp_path, ["What is Lumen?"])
    assert out[0]["targets"] == [{"target": rc.UE_SOURCE, "ref": ""}]


def test_ue_explicit_web_target_is_rerouted_not_kept(ue, tmp_path: Path) -> None:
    out = re_.normalize_scout_questions(tmp_path, [{"text": "How does Lumen work?", "target": "web"}])
    assert out[0]["targets"] == [{"target": rc.UE_SOURCE, "ref": ""}]


def test_ue_target_line_names_unreal_without_empty_ref(ue, tmp_path: Path) -> None:
    rel = re_.write_ask(tmp_path, "s", "Ask", ["How does Nanite cull?"])
    text = (tmp_path / rel).read_text(encoding="utf-8")
    assert "Target: unreal\n" in text and "``" not in text


def test_non_ue_default_stays_web(plain, tmp_path: Path) -> None:
    out = re_.normalize_scout_questions(tmp_path, ["q"])
    assert out[0]["targets"] == [{"target": rc.DEFAULT_SCOUT_TARGET, "ref": ""}]
    assert rc.DEFAULT_SCOUT_TARGET == "web"


def test_non_ue_refuses_the_unreal_target(plain, tmp_path: Path) -> None:
    with pytest.raises(PipelineEmitRefused) as err:
        re_.normalize_scout_questions(tmp_path, [{"text": "q", "target": "unreal"}])
    assert "UE-declared" in str(err.value.reasons)


def test_ue_without_a_resolvable_route_refuses_never_falls_back_to_web(ue_unroutable, tmp_path: Path) -> None:
    with pytest.raises(PipelineEmitRefused) as err:
        re_.normalize_scout_questions(tmp_path, ["How does Lumen work?"])
    text = " ".join(err.value.reasons)
    assert "cannot route" in text and "--amend-research" in text


def test_ue_unroutable_keeps_an_explicit_web_target_as_web_and_skips_the_bare_question(ue_unroutable, tmp_path: Path) -> None:
    skipped: list = []
    out = re_.normalize_scout_questions(tmp_path, [{"text": "w", "target": "web"}, "How does Nanite cull?"], skipped=skipped)
    assert out == [{"text": "w", "targets": [{"target": "web", "ref": ""}]}]
    assert [s["question"] for s in skipped] == [2]


def test_ue_unroutable_brief_sending_ue_to_the_web_is_still_refused(ue_unroutable, tmp_path: Path) -> None:
    with pytest.raises(PipelineEmitRefused):
        re_._write_brief(tmp_path, "s/brief.md", "Research Unreal Lumen with WebSearch.\n")
    assert not (tmp_path / "s/brief.md").exists()


def test_ue_segments_drop_the_web_pipeline() -> None:
    names = [p for p, _ in _seg(SHAPE_WEB, ue_route=ROUTE)]
    assert names == ["scouts"]


def test_non_ue_segments_keep_the_web_pipeline() -> None:
    assert [p for p, _ in _seg(SHAPE_WEB)] == ["web", "scouts"]


def test_ue_shape_with_only_web_is_refused() -> None:
    with pytest.raises(PipelineEmitRefused):
        _seg(SHAPE_WEB_ONLY, ue_route=ROUTE)


def test_ue_deep_roster_fallback_is_the_addon_member_not_web() -> None:
    (_, inputs), = _seg(SHAPE_DEEP, ue_route=ROUTE)
    roster = inputs.lists["roster"]
    assert {"slug": rc.UE_SOURCE, "agent_type": ROUTE["agent_type"]} in roster
    assert all(m["agent_type"] != rc.SOURCE_SPECIALIST["web"] for m in roster)


def test_ue_deep_roster_replaces_a_named_web_source() -> None:
    (_, inputs), = _seg(SHAPE_DEEP, ue_route=ROUTE, sources=("web", "repo"))
    slugs = [m["slug"] for m in inputs.lists["roster"]]
    assert "web" not in slugs and rc.UE_SOURCE in slugs and "repo" in slugs


def test_non_ue_deep_roster_fallback_stays_web() -> None:
    (_, inputs), = _seg(SHAPE_DEEP)
    assert {"slug": "web", "agent_type": rc.SOURCE_SPECIALIST["web"]} in inputs.lists["roster"]


def test_ue_brief_sending_ue_to_the_web_is_refused_and_unwritten(ue, tmp_path: Path) -> None:
    with pytest.raises(PipelineEmitRefused):
        re_._write_brief(tmp_path, "s/brief.md", "Research Unreal Lumen with WebSearch.\n")
    assert not (tmp_path / "s/brief.md").exists()


def test_ue_brief_that_forbids_the_web_is_written(ue, tmp_path: Path) -> None:
    re_._write_brief(tmp_path, "s/brief.md", "Research Unreal Lumen. No WebSearch for an Unreal fact.\n")
    assert (tmp_path / "s/brief.md").is_file()


def test_non_ue_brief_with_web_is_written(plain, tmp_path: Path) -> None:
    re_._write_brief(tmp_path, "s/brief.md", "Research Unreal Lumen with WebSearch.\n")
    assert (tmp_path / "s/brief.md").is_file()
