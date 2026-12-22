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
        {"id": "R2", "source_text": "Which sweeps halt a minted run", "anchor": _REVISE_ANCHOR, "kind": "question"},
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
        [{"id": "R1", "source_text": "ask words", "anchor": "relayed"},
         {"id": "R2", "source_text": "more", "anchor": _REVISE_ANCHOR, "kind": "question"}],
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


_CLASSES = (
    "PM goal steering", "framing and constraints", "PM goal steering", "framing and constraints",
    "evidence, status and constraints", "evidence, status and constraints", "evidence, status and constraints",
    "operating permission and scope", "recovery steering",
)
_NOTE_BODIES = [f"Revision {n}, {kind}: keep the unreal editor closed.\nSecond line {n}." for n, kind in enumerate(_CLASSES, 1)]


def _one_question_nine_notes(repo, extra=(), **research):
    rows = [{"id": "R1", "source_text": "What halts the run", "anchor": "relayed"}]
    rows += [{"id": f"N{n}", "source_text": body, "anchor": _REVISE_ANCHOR} for n, body in enumerate(_NOTE_BODIES, 1)]
    return _sizing(repo, [*rows, *extra], **research)


def _questions_of(ctx):
    return ctx["shape"]["segments"][0]["lists"]["questions"]


@pytest.mark.parametrize("research", [{}, {"questions": ["What halts the run"]}])
def test_note_revisions_never_become_or_join_a_question_and_are_each_carried_once(repo, research):
    ctx = _setup(repo, _one_question_nine_notes(repo, **research))
    ask = (repo / ctx["brief"]).read_text(encoding="utf-8")
    assert len(_questions_of(ctx)) == 1
    assert "Target:" not in ask and "repo target:" not in ask
    for n, body in enumerate(_NOTE_BODIES, 1):
        assert ask.count(body) == 1
        assert f"### N{n} (note)\n\n{body}\n" in ask
        assert f"- N{n} |" not in ask
    assert [ask.index(b) for b in _NOTE_BODIES] == sorted(ask.index(b) for b in _NOTE_BODIES)


def test_two_questions_and_two_notes_keep_two_questions(repo):
    rows = [
        {"id": "R1", "source_text": "ask words", "anchor": "relayed"},
        {"id": "rev-1", "source_text": "synthesis steering", "anchor": _REVISE_ANCHOR},
        {"id": "rev-2", "source_text": "scope correction", "anchor": _REVISE_ANCHOR},
    ]
    ctx = _setup(repo, _sizing(repo, rows, questions=["First question?", "Second question?"]))
    ask = (repo / ctx["brief"]).read_text(encoding="utf-8")
    assert len(_questions_of(ctx)) == 2 and "Target:" not in ask
    assert ask.count("synthesis steering") == 1 and ask.count("scope correction") == 1


@pytest.mark.parametrize("research", [{}, {"questions": ["What halts the run"]}])
def test_a_question_kind_revision_adds_exactly_one_question(repo, research):
    extra = [{"id": "Q2", "source_text": "Which sweeps halt a minted run", "anchor": _REVISE_ANCHOR, "kind": "question"}]
    ctx = _setup(repo, _one_question_nine_notes(repo, extra, **research))
    ask = (repo / ctx["brief"]).read_text(encoding="utf-8")
    assert len(_questions_of(ctx)) == 2
    assert "- Q2 | 2026-12-16T14:00:00Z | question 2 |" in ask and "### Q2" not in ask


def test_notes_reach_the_brief_when_the_given_questions_replace_the_sizings(repo):
    rel = _sizing(repo, [{"id": "N1", "source_text": "only a note", "anchor": _REVISE_ANCHOR}])
    ctx = _setup(repo, rel, lists={"questions": ["Other?"]})
    assert (repo / ctx["brief"]).read_text(encoding="utf-8").count("only a note") == 1


@pytest.mark.parametrize("research", [{}, {"questions": ["ask words"]}])
def test_the_owner_map_promotes_a_register_revision_row_by_its_row_id(repo, research):
    rows = [
        {"id": "R1", "source_text": "ask words", "anchor": "relayed"},
        {"id": "R2", "source_text": "does it hold", "anchor": _REVISE_ANCHOR},
    ]
    ctx = _setup(repo, _sizing(repo, rows, **research), revision_kinds={"R2": "question"})
    assert len(_questions_of(ctx)) == 2
    assert "- R2 | 2026-12-16T14:00:00Z | question 2 |" in (repo / ctx["brief"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("how", ["param", "destination"])
def test_a_local_only_run_gives_no_revision_the_ue_target_and_keeps_the_asks_own(repo, monkeypatch, how):
    from coordinator_core.ops import _research_local
    from coordinator_core.ops.dispatch_emit import research_emit

    monkeypatch.setattr(research_emit._ue_route, "route_for", lambda root, **k: {"agent_type": "ue:scout"})
    monkeypatch.setattr(_research_local, "local_root", lambda: repo / "local")
    research = {"destination": "local-only"} if how == "destination" else {}
    params = {"local_only": True} if how == "param" else {}
    rows = [
        {"id": "R1", "source_text": "How does Nanite cull", "anchor": "relayed"},
        {"id": "Q2", "source_text": "How does Lumen trace", "anchor": _REVISE_ANCHOR, "kind": "question"},
    ]
    ctx = _setup(repo, _sizing(repo, rows, **research), **params)
    ask = (repo / ctx["brief"]).read_text(encoding="utf-8")
    assert ask.count("Target: unreal") == 1
    assert [t["targets"][0]["target"] for t in ctx["shape"]["scout_targets"]] == ["unreal", "web"]


def test_the_same_run_online_keeps_the_ue_target(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import research_emit

    monkeypatch.setattr(research_emit._ue_route, "route_for", lambda root, **k: {"agent_type": "ue:scout"})
    ctx = _setup(repo, _sizing(repo, [{"id": "R1", "source_text": "How does Nanite cull", "anchor": "relayed"}]))
    assert "Target: unreal" in (repo / ctx["brief"]).read_text(encoding="utf-8")
