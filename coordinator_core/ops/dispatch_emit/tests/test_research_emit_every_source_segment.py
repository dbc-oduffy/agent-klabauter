"""research emit: every selected source gets a segment, a UE repo's web source included."""

from __future__ import annotations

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


def test_a_ue_route_with_an_unreal_topic_keeps_web_beside_repo() -> None:
    shape, pairs = _shape_and_pairs(ue_route=ROUTE)
    assert [p for p, _ in pairs] == ["web", "repo"]


def test_keyed_repo_segments_sit_beside_web() -> None:
    shape, pairs = _shape_and_pairs(repo_segments=[("a", "a.md"), ("b", "b.md")])
    assert [p for p, _ in pairs] == ["web", "repo", "repo"]


def test_emit_with_web_and_repo_on_a_non_unreal_topic_yields_both_segments(repo, capsys, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import op as op_module
    from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import _real_content_root

    monkeypatch.setattr(op_module, "_pipeline_content_root", _real_content_root)
    rel = _write_sizing(repo, "--research-class", "corpus", *SOURCES, "--research-question", "How do tides work?")
    capsys.readouterr()
    code, reply = _run(capsys, ["--from-sizing", rel])
    assert code == cli_module.EXIT_OK and reply["ok"]
    assert {s["pipeline"] for s in reply["segments"]} >= {"web", "repo"}


def test_emit_with_web_and_repo_on_an_unreal_topic_in_a_ue_repo_yields_both_segments(repo, capsys, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import op as op_module
    from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import _real_content_root

    monkeypatch.setattr(op_module, "_pipeline_content_root", _real_content_root)
    monkeypatch.setattr(re_, "ue_route_state", lambda root: (dict(ROUTE), None))
    rel = _write_sizing(repo, "--research-class", "corpus", *SOURCES, "--research-question", "How does Unreal Lumen work?")
    capsys.readouterr()
    code, reply = _run(capsys, ["--from-sizing", rel])
    assert code == cli_module.EXIT_OK and reply["ok"]
    assert {s["pipeline"] for s in reply["segments"]} >= {"web", "repo"}
