"""An advice-only sizing revised with a note that requests no build stays one run; an explicit build request still splits."""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.ask_gate import _handler
from coordinator_core.ops.dispatch_emit.read_only_ask import requests_build, sizing_requests_build
from coordinator_core.warp_fire import fire_command

REL = "state/sizings/2026-12-16-revise-no-build.yaml"
RESEARCH = {"value_class": "scouts", "appetite": "small", "sources": ["web"], "questions": ["what budget?"]}
ADVICE = "What budget should we plan for the fixed-tick server? Advice only."
R2 = "staff hardware and fixed tick context"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / "docs").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    return tmp_path


def _put(repo, intent, row_texts, **research_extra):
    rows = [
        {"id": f"R{i + 1}", "source_text": t, "anchor": "pm_verbatims turn 0", "surface": "cli",
         "status": "open", "claimed_by": []}
        for i, t in enumerate(row_texts)
    ]
    doc = {
        "schema": "sizing-object", "name": "revise fixture", "intent": intent,
        "estimate": {"tshirt": "S", "provisional": True}, "route": "spec-dispatch", "detents": [],
        "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-fixture-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": None},
        "research": {**RESEARCH, **research_extra},
        "requirement_register": {"sources": [{"doc": REL, "ref": "pm_verbatims"}], "rows": rows},
    }
    (repo / REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def _files(repo):
    return sorted(p.name for p in (repo / "state" / "sizings").iterdir())


def test_r2_revision_on_advice_only_run_stays_one_run(repo):
    _put(repo, "Advise on the server budget.", ["Advise on the server budget.", R2], then_build=True)
    verdict = _handler({"sizing_path": REL, "writes": ["docs/a.md"]}, repo)
    assert verdict["halt"]["kind"] == "research", verdict
    assert "split" not in verdict["halt"]
    assert verdict["halt"]["fire"] == [fire_command(REL)]
    assert _files(repo) == ["2026-12-16-revise-no-build.yaml"]


def _gate_via_build(monkeypatch, repo, seen):
    from coordinator_core.ops.dispatch_emit import halt_resume_build

    def fake_build(root, run_id):
        verdict = _handler({"sizing_path": REL, "writes": ["docs/a.md"]}, root)
        seen.append(verdict)
        return {"composed_script_rel": None, "gate_verdict": verdict}

    monkeypatch.setattr(halt_resume_build, "build", fake_build)


def test_reemit_resume_script_on_r2_revision_reports_no_split(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit.requirements_ledger import _reemit_resume_script

    _put(repo, "Advise on the server budget.", ["Advise on the server budget.", R2], then_build=True)
    seen: list = []
    _gate_via_build(monkeypatch, repo, seen)
    reason = _reemit_resume_script(repo, "ask-20261216T000000-abc123")
    assert seen and "split" not in seen[0]["halt"]
    assert "also asks for a build" not in str(reason)
    assert _files(repo) == ["2026-12-16-revise-no-build.yaml"]


def test_reemit_resume_script_on_explicit_build_still_splits(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit.requirements_ledger import _reemit_resume_script

    _put(repo, "Advise on the server budget.", [R2, "Then implement the budget tool."], then_build=True)
    seen: list = []
    _gate_via_build(monkeypatch, repo, seen)
    _reemit_resume_script(repo, "ask-20261216T000000-abc123")
    assert "split" in seen[0]["halt"]


def test_explicit_build_request_in_a_revision_still_splits(repo):
    _put(repo, "Advise on the server budget.", ["Advise on the server budget.", R2, "Then implement the budget tool."],
         then_build=True)
    verdict = _handler({"sizing_path": REL, "writes": ["docs/a.md"]}, repo)
    split = verdict["halt"]["split"]
    assert split["build"]["after"] == [split["research"]["run_id"]]
    assert any(n.endswith("-build.yaml") for n in _files(repo))


def test_explicit_negation_still_wins_over_a_build_word(repo):
    _put(repo, "Build nothing: advice only, no builds.", [R2], then_build=True)
    verdict = _handler({"sizing_path": REL, "writes": ["docs/a.md"]}, repo)
    assert "split" not in verdict["halt"]
    assert _files(repo) == ["2026-12-16-revise-no-build.yaml"]


@pytest.mark.parametrize("text", ["Build the tool", "then write the doc", "Implement it", "please fix the bug"])
def test_requests_build_true(text):
    assert requests_build(text) is True


@pytest.mark.parametrize("text", [R2, "", "advice on budget", "fixed tick rate", "hardware staffing",
                                  "add staff hardware context", "write up a budget", "create a cost table",
                                  "edit the assumptions"])
def test_requests_build_false(text):
    assert requests_build(text) is False


def test_sizing_requests_build_reads_intent_and_rows():
    assert sizing_requests_build({"intent": "Build X"}) is True
    assert sizing_requests_build({"intent": "x", "requirement_register": {"rows": [{"source_text": "implement Y"}]}}) is True
    assert sizing_requests_build({"intent": "advice", "requirement_register": {"rows": [{"source_text": R2}]}}) is False
    assert sizing_requests_build({}) is False
