"""The run-time footprint placeholder is never a build write: a writes-less research sizing gets the plain research halt."""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.ask_gate import RUN_TIME_FOOTPRINT_PLACEHOLDER, _handler
from coordinator_core.ops.dispatch_emit.op import _gate_sizing_at_emit
from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused
from coordinator_core.warp_fire import fire_command

REL = "state/sizings/2026-12-15-placeholder-writes.yaml"
RESEARCH = {"value_class": "scouts", "appetite": "small", "sources": ["web"], "questions": ["why?"]}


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
        "name": "placeholder fixture",
        "intent": "evidence closure",
        "estimate": {"tshirt": "S", "provisional": True},
        "route": "research",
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


def test_placeholder_writes_get_a_plain_research_halt(repo):
    _put(repo, dict(RESEARCH))
    verdict = _handler({"sizing_path": REL, "writes": [RUN_TIME_FOOTPRINT_PLACEHOLDER]}, repo)
    assert verdict["halt"]["kind"] == "research", verdict
    assert "split" not in verdict["halt"]
    assert verdict["halt"]["fire"] == [fire_command(REL)]
    assert _sizing_files(repo) == ["2026-12-15-placeholder-writes.yaml"]


def test_real_writes_still_split(repo):
    _put(repo, dict(RESEARCH), intent="Build the review tool after research.")
    verdict = _handler({"sizing_path": REL, "writes": ["docs/a.md"]}, repo)
    assert "split" in verdict["halt"]
    assert any(name.endswith("-build.yaml") for name in _sizing_files(repo))


def test_placeholder_beside_real_writes_splits_on_the_real_ones_only(repo):
    _put(repo, dict(RESEARCH), intent="Build the review tool after research.")
    verdict = _handler({"sizing_path": REL, "writes": [RUN_TIME_FOOTPRINT_PLACEHOLDER, "docs/a.md"]}, repo)
    build = yaml.safe_load(
        next((repo / "state" / "sizings" / n).read_text(encoding="utf-8")
             for n in _sizing_files(repo) if n.endswith("-build.yaml"))
    )
    assert "split" in verdict["halt"]
    assert RUN_TIME_FOOTPRINT_PLACEHOLDER not in build.get("writes", [])


def test_then_build_still_splits_with_no_writes(repo):
    _put(repo, {**RESEARCH, "then_build": True}, intent="Build the review tool after research.")
    verdict = _handler({"sizing_path": REL, "writes": [RUN_TIME_FOOTPRINT_PLACEHOLDER]}, repo)
    assert "split" in verdict["halt"]


def test_resume_gate_on_a_writes_less_research_sizing_names_the_research_fire_and_mints_nothing(repo):
    _put(repo, dict(RESEARCH))
    with pytest.raises(SizingFireRefused) as excinfo:
        _gate_sizing_at_emit(repo, REL, [])
    assert fire_command(REL) in str(excinfo.value.args[0])
    assert _sizing_files(repo) == ["2026-12-15-placeholder-writes.yaml"]
