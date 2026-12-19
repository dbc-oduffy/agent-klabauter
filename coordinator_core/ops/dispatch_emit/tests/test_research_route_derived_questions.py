"""A research sizing with no questions derives one question per recorded requirement; a sizing with questions derives one only for a requirement no question owns."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

_FIXTURE = Path(__file__).parent / "fixtures" / "pipeline_research_probe"
_REVISE_ANCHOR = "revision@2026-12-16T14:00:00Z from peer-1"


@pytest.fixture
def repo(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: _FIXTURE)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-research")
    return tmp_path


def _sizing(repo, rows, **research):
    (repo / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (repo / "state" / "sizings" / "s.yaml").write_text(
        yaml.safe_dump({
            "research": {"value_class": "scouts", "appetite": "medium", **research},
            "requirement_register": {"rows": rows},
        }),
        encoding="utf-8",
    )
    return "state/sizings/s.yaml"


def _setup(repo, rel, **params):
    return op_module._research_route_setup(params, repo, rel, None)[0]


def test_a_sizing_with_no_questions_maps_each_requirement_to_a_derived_question(repo):
    rel = _sizing(repo, [
        {"id": "R1", "source_text": "Why does the guard deny the chain emit", "anchor": "relayed"},
        {"id": "R2", "source_text": "Which sweeps halt a minted run", "anchor": _REVISE_ANCHOR},
    ])
    ctx = _setup(repo, rel)
    ask = (repo / ctx["brief"]).read_text(encoding="utf-8")
    assert "## Requirement coverage" in ask
    assert "Why does the guard deny the chain emit" in ask and "Which sweeps halt a minted run" in ask
    assert "- R1 | - | question 1 |" in ask and "gap: none" in ask
    assert "- R2 | 2026-12-16T14:00:00Z | question 2 |" in ask
    assert "gap: no question" not in ask


def test_requirements_sharing_a_text_share_one_derived_question(repo):
    rel = _sizing(repo, [
        {"id": "R1", "source_text": "Same words", "anchor": "relayed"},
        {"id": "R2", "source_text": "Same words", "anchor": "relayed"},
    ])
    questions, mapping = op_module._derive_requirement_questions(repo, rel, yaml.safe_load((repo / rel).read_text()))
    assert questions == ["Same words"]
    assert mapping == [{"question": 1, "requirements": ["R1", "R2"]}]


def test_a_requirement_with_no_text_is_asked_by_its_id(repo):
    sizing = {"requirement_register": {"rows": [{"id": "R7", "source_text": "", "anchor": "relayed"}]}}
    questions, mapping = op_module._derive_requirement_questions(repo, "state/sizings/s.yaml", sizing)
    assert questions == ["Research requirement R7"] and mapping == [{"question": 1, "requirements": ["R7"]}]


def test_a_sizing_with_no_requirement_and_no_questions_derives_nothing(repo):
    assert op_module._derive_requirement_questions(repo, "state/sizings/s.yaml", {}) == ([], [])


def test_a_sizing_with_questions_derives_a_question_for_an_unmapped_requirement(repo):
    rel = _sizing(
        repo,
        [{"id": "R1", "source_text": "ask words", "anchor": "relayed"}, {"id": "R2", "source_text": "more", "anchor": _REVISE_ANCHOR}],
        questions=["Alpha?", "Beta?"],
        question_requirements=[{"question": 1, "requirements": ["R1"]}],
    )
    ask = (repo / _setup(repo, rel)["brief"]).read_text(encoding="utf-8")
    assert "- R2 | 2026-12-16T14:00:00Z | question 3 | more | finding: pending | gap: none" in ask


def test_a_sizing_with_questions_never_derives_extra_questions(repo):
    rel = _sizing(
        repo,
        [{"id": "R1", "source_text": "ask words", "anchor": "relayed"}],
        questions=["Alpha?", "Beta?"],
    )
    ctx = _setup(repo, rel)
    ask = (repo / ctx["brief"]).read_text(encoding="utf-8")
    assert "Alpha?" in ask and "Beta?" in ask
    assert "ask words" not in ask.split("## Requirement coverage")[0]
    assert len(ctx["shape"]["segments"][0]["lists"]["questions"]) == 2
