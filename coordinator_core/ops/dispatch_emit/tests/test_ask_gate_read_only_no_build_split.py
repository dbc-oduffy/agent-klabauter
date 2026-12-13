"""ask_gate emits a bare research halt, never a build split, for an ask whose text rules out builds."""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.ask_gate import _handler, _research_build_split_verdict
from coordinator_core.warp_fire import fire_command

REL = "state/sizings/2026-12-13-read-only-gate.yaml"
RESEARCH = {"value_class": "scouts", "appetite": "small", "sources": ["web"], "questions": ["why?"]}
WITNESS = "Critique the goal-net design. No builds or launches for this critique."


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / "docs").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    return tmp_path


def _put(repo, research, **fields):
    doc = {
        "schema": "sizing-object",
        "name": "read-only fixture",
        "intent": "research then write",
        "estimate": {"tshirt": "S", "provisional": True},
        "route": "spec-dispatch",
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-fixture-abc123",
        "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": None},
        "research": research,
        **fields,
    }
    (repo / REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def _sizing_files(repo):
    return sorted(p.name for p in (repo / "state" / "sizings").iterdir())


def test_read_only_ask_with_writes_and_then_build_gets_a_bare_research_halt(repo):
    _put(repo, {**RESEARCH, "then_build": True}, intent=WITNESS)
    verdict = _handler({"sizing_path": REL, "writes": ["docs/a.md"]}, repo)
    assert verdict["halt"]["kind"] == "research", verdict
    assert "split" not in verdict["halt"]
    assert verdict["halt"]["fire"] == [fire_command(REL)]
    assert _sizing_files(repo) == ["2026-12-13-read-only-gate.yaml"]


def test_read_only_text_in_a_register_row_also_blocks_the_split(repo):
    _put(
        repo, {**RESEARCH, "then_build": True},
        requirement_register={
            "sources": [{"doc": REL, "ref": "pm_verbatims"}],
            "rows": [{"id": "R1", "source_text": "Read-only review, no builds.", "anchor": "pm_verbatims turn 0",
                      "surface": "cli", "status": "open", "claimed_by": []}],
        },
    )
    verdict = _handler({"sizing_path": REL, "writes": ["docs/a.md"]}, repo)
    assert verdict["halt"]["kind"] == "research" and "split" not in verdict["halt"]
    assert _sizing_files(repo) == ["2026-12-13-read-only-gate.yaml"]


def test_control_ask_without_negation_still_splits(repo):
    _put(repo, {**RESEARCH, "then_build": True}, intent="Build the review tool after research.")
    verdict = _handler({"sizing_path": REL, "writes": ["docs/a.md"]}, repo)
    assert verdict["halt"]["kind"] == "research"
    split = verdict["halt"]["split"]
    assert split["build"]["after"] == [split["research"]["run_id"]]
    assert any(name.endswith("-build.yaml") for name in _sizing_files(repo))


def test_split_verdict_refuses_a_read_only_sizing_and_writes_nothing(repo):
    _put(repo, {**RESEARCH, "then_build": True}, intent=WITNESS)
    sizing = yaml.safe_load((repo / REL).read_text(encoding="utf-8"))
    verdict = _research_build_split_verdict(repo, sizing, REL, ["docs/a.md"])
    assert verdict.arm is None and verdict.halt["kind"] == "refusal" and "split" not in verdict.halt
    assert _sizing_files(repo) == ["2026-12-13-read-only-gate.yaml"]
