"""research emit: every selected source gets a segment, or the emit refuses naming the source and the remedy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops import research_shape
from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import research_emit as re_
from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import _run, _write_sizing, repo  # noqa: F401

ROUTE = {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"}
SOURCES = ("--research-source", "web", "--research-source", "repo", "--research-target", "repo=some/repo")


def _shape_and_pairs(**kw):
    shape = research_shape.shape({"value_class": "corpus", "sources": ["web", "repo"]})
    return shape, re_.segments_for(shape, brief_rel="b.md", scratch_rel="s", **kw)


def test_helper_reports_no_missing_source_when_every_pipeline_has_a_segment() -> None:
    shape, pairs = _shape_and_pairs()
    assert [p for p, _ in pairs] == ["web", "repo"]
    assert re_.missing_source_segments(shape, pairs) == []


def test_helper_names_web_when_the_ue_route_drops_it_for_an_unreal_topic() -> None:
    shape, pairs = _shape_and_pairs(ue_route=ROUTE, topic="How does Unreal Lumen work?")
    assert [p for p, _ in pairs] == ["repo"]
    assert re_.missing_source_segments(shape, pairs) == ["web"]


def test_helper_counts_keyed_repo_segments_as_covering_repo() -> None:
    shape, pairs = _shape_and_pairs(repo_segments=[("a", "a.md"), ("b", "b.md")])
    assert [p for p, _ in pairs] == ["web", "repo", "repo"]
    assert re_.missing_source_segments(shape, pairs) == []


def test_emit_with_web_and_repo_on_a_non_unreal_topic_yields_both_segments(repo, capsys, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import op as op_module
    from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import _real_content_root

    monkeypatch.setattr(op_module, "_pipeline_content_root", _real_content_root)
    rel = _write_sizing(repo, "--research-class", "corpus", *SOURCES, "--research-question", "How do tides work?")
    capsys.readouterr()
    code, reply = _run(capsys, ["--from-sizing", rel])
    assert code == cli_module.EXIT_OK and reply["ok"]
    assert {s["pipeline"] for s in reply["segments"]} >= {"web", "repo"}


def test_emit_refuses_naming_web_when_the_ue_route_would_drop_it(repo, capsys, monkeypatch) -> None:
    monkeypatch.setattr(re_, "ue_route_state", lambda root: (dict(ROUTE), None))
    rel = _write_sizing(repo, "--research-class", "corpus", *SOURCES, "--research-question", "How does Unreal Lumen work?")
    capsys.readouterr()
    code = cli_module.main(["--from-sizing", rel])
    captured = capsys.readouterr()
    assert code != cli_module.EXIT_OK
    err = captured.err + captured.out
    assert "'web'" in err and "gets no segment" in err
    assert "sizing-assemble --research-source repo" in err
    emitted = list(Path(repo).rglob("emitted.json"))
    assert emitted == [] or all("web" not in json.loads(p.read_text(encoding="utf-8")).get("segments", []) for p in emitted)
