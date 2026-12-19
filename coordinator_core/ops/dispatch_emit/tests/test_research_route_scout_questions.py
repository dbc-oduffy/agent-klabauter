"""Research route: `scout_questions` / `scout_mode` params drive per-question scouts and the reply's targets."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit.pipeline_contract import PipelineEmitRefused

_FIXTURE = Path(__file__).parent / "fixtures" / "pipeline_research_probe"


@pytest.fixture
def repo(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: _FIXTURE)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-research")
    return tmp_path


_QS = [
    "What does the web say?",
    {"text": "How does a work?", "target": "repo", "ref": "src/a.py"},
    {"text": "Is tool present?", "target": "local", "ref": "claude-json-keys"},
]


def _setup(repo, **extra):
    params = {"scout_questions": _QS, **extra}
    ctx, _, _ = op_module._research_route_setup(params, repo, None, "Feasibility ask")
    return ctx


def test_split_gives_one_slug_per_question_and_reports_targets(repo):
    ctx = _setup(repo)
    shape = ctx["shape"]
    slugs = shape["segments"][0]["lists"]["questions"]
    assert len(slugs) == 3 and "question" not in slugs
    assert shape["scout_mode"] == "split"
    assert shape["scout_targets"] == [
        {"slug": slugs[0], "targets": [{"target": "web", "ref": ""}]},
        {"slug": slugs[1], "targets": [{"target": "repo", "ref": "src/a.py"}]},
        {"slug": slugs[2], "targets": [{"target": "local", "ref": "claude-json-keys"}]},
    ]
    ask = (repo / ctx["brief"]).read_text(encoding="utf-8")
    assert "Target: repo `src/a.py`" in ask and "Target: local `claude-json-keys`" in ask


def test_combine_gives_one_combined_scout(repo):
    ctx = _setup(repo, scout_mode="combine")
    shape = ctx["shape"]
    assert shape["segments"][0]["lists"]["questions"] == ["question"]
    assert shape["scout_mode"] == "combine"
    assert [t["slug"] for t in shape["scout_targets"]] == ["question"] * 3
    assert "## question" in (repo / ctx["brief"]).read_text(encoding="utf-8")


def test_mode_or_targets_change_the_run_id(repo):
    assert _setup(repo)["run_id"] != _setup(repo, scout_mode="combine")["run_id"]


def test_bare_ask_reports_no_targets(repo):
    ctx, _, _ = op_module._research_route_setup({}, repo, None, "What is X?")
    assert ctx["shape"]["scout_targets"] == [] and ctx["shape"]["scout_mode"] == "split"


def test_unknown_mode_is_refused(repo):
    with pytest.raises(PipelineEmitRefused, match="scout_mode"):
        _setup(repo, scout_mode="both")


def test_scout_questions_with_lists_questions_is_refused(repo):
    with pytest.raises(PipelineEmitRefused, match="lists.questions"):
        _setup(repo, lists={"questions": ["q"]})


def test_scout_questions_with_from_sizing_is_refused(repo):
    with pytest.raises(PipelineEmitRefused, match="from_sizing"):
        op_module._research_route_setup({"scout_questions": _QS}, repo, "some/sizing.yaml", None)


def test_bad_target_is_refused_naming_the_question(repo):
    bad = [{"text": "q", "target": "repo", "ref": "no/such/path"}]
    with pytest.raises(PipelineEmitRefused, match="scout question 1"):
        _setup(repo, scout_questions=bad)


_REVISE_ANCHOR = "revision@2026-12-16T14:00:00Z from peer-1"


def _sizing_with_register(repo, question_requirements=None, **research):
    block = {"value_class": "scouts", "appetite": "medium", "questions": ["Alpha?", "Beta?"], **research}
    if question_requirements is not None:
        block["question_requirements"] = question_requirements
    (repo / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (repo / "state" / "sizings" / "s.yaml").write_text(
        yaml.safe_dump({
            "research": block,
            "requirement_register": {"rows": [
                {"id": "R1", "source_text": "ask words", "anchor": "relayed"},
                {"id": "R2", "source_text": "added by revise", "anchor": _REVISE_ANCHOR},
            ]},
        }),
        encoding="utf-8",
    )
    return "state/sizings/s.yaml"


def _from_sizing(repo, rel, **params):
    return op_module._research_route_setup(params, repo, rel, None)[0]


def test_from_sizing_lists_every_mapped_requirement_with_revision_question_and_owner(repo):
    rel = _sizing_with_register(repo, [{"question": 1, "requirements": ["R1"]}, {"question": 2, "requirements": ["R2"]}])
    ctx = _from_sizing(repo, rel)
    ask = (repo / ctx["brief"]).read_text(encoding="utf-8")
    assert "## Requirement coverage" in ask
    assert "- R2 | 2026-12-16T14:00:00Z | question 2 | beta | finding: pending | gap: none" in ask
    assert "- R1 | - | question 1 | alpha | finding: pending | gap: none" in ask


def test_synthesis_is_told_to_close_each_coverage_row_with_evidence_or_a_gap(repo):
    rel = _sizing_with_register(repo, [{"question": 1, "requirements": ["R1", "R2"]}])
    ask = (repo / _from_sizing(repo, rel)["brief"]).read_text(encoding="utf-8")
    assert "`evidence: <path#anchor>` or `unresolved gap: <why>`" in ask
    assert ask.index("unresolved gap: <why>") < ask.index("\n## Requirement coverage\n")


def test_an_unmapped_requirement_refuses_naming_it_before_any_run_is_minted(repo):
    rel = _sizing_with_register(repo, [{"question": 1, "requirements": ["R1"]}])
    with pytest.raises(PipelineEmitRefused) as refused:
        _from_sizing(repo, rel)
    text = "\n".join(refused.value.reasons)
    assert "R2: added by revise" in text and "R1:" not in text
    assert "--research-question-requirement" in text
    assert not (repo / "scratch").exists()


def test_a_sizing_with_no_question_mapping_refuses_every_row(repo):
    with pytest.raises(PipelineEmitRefused) as refused:
        _from_sizing(repo, _sizing_with_register(repo))
    text = "\n".join(refused.value.reasons)
    assert "R1: ask words" in text and "R2: added by revise" in text


def test_a_live_revise_note_is_a_requirement_row_and_needs_a_question(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    monkeypatch.setattr(ledger, "_run_of_sizing", lambda p, root: ({"run_id": "ask-1"}, None))
    note = {"id": "N1", "note": "carry Q1 too", "at": "2026-12-16T14:18:48Z", "run": "ask-1", "retracted": None}
    gone = {"id": "N2", "note": "withdrawn one", "at": "2026-12-16T14:19:48Z", "run": "ask-1", "retracted": {"reason": "x"}}
    monkeypatch.setattr(ledger, "carried_notes", lambda root, run_id: [note, gone])
    both = [{"question": 1, "requirements": ["R1", "R2"]}]
    rel = _sizing_with_register(repo, both)
    with pytest.raises(PipelineEmitRefused) as refused:
        _from_sizing(repo, rel)
    text = "\n".join(refused.value.reasons)
    assert "ask-1:N1: carry Q1 too" in text and "ask-1:N2" not in text
    rel = _sizing_with_register(repo, [{"question": 2, "requirements": ["R1", "R2", "ask-1:N1"]}])
    ask = (repo / _from_sizing(repo, rel)["brief"]).read_text(encoding="utf-8")
    assert "- ask-1:N1 | ask-1:N1 | question 2 | beta | finding: pending | gap: none" in ask


def test_a_mapping_that_names_no_question_or_no_row_is_refused(repo):
    with pytest.raises(PipelineEmitRefused, match="not one of the 2 emitted questions"):
        _from_sizing(repo, _sizing_with_register(repo, [{"question": 3, "requirements": ["R1"]}]))
    with pytest.raises(PipelineEmitRefused, match="R404"):
        _from_sizing(repo, _sizing_with_register(repo, [{"question": 1, "requirements": ["R404"]}]))


def test_given_questions_replacing_the_sizings_are_refused_naming_both(repo):
    rel = _sizing_with_register(repo, [{"question": 1, "requirements": ["R1", "R2"]}])
    with pytest.raises(PipelineEmitRefused, match=r"lists\.questions .* research\.question_requirements"):
        _from_sizing(repo, rel, lists={"questions": ["Other?"]})


def test_a_sizing_without_recorded_requirements_emits_no_coverage_section(repo):
    (repo / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (repo / "state" / "sizings" / "plain.yaml").write_text(
        yaml.safe_dump({"research": {"value_class": "scouts", "appetite": "medium", "questions": ["Alpha?"]}}), encoding="utf-8"
    )
    ask = (repo / _from_sizing(repo, "state/sizings/plain.yaml")["brief"]).read_text(encoding="utf-8")
    assert "Requirement coverage" not in ask


@pytest.mark.parametrize(
    "ask, count",
    [("1. Alpha?\n2. Beta?\n3. Gamma?\n", 3), ("Is the thing feasible?", 1)],
)
def test_assembler_derived_questions_mapped_to_r1_are_accepted_by_emit(repo, ask, count):
    from coordinator_core import sizing_assemble as sa

    questions = sa.derive_research_questions(ask)
    block, errors = sa.build_research_block(
        "scouts", None, [], None, [], questions,
        question_requirements=[f"{n}=R1" for n in range(1, len(questions) + 1)],
    )
    assert errors == [] and len(block["questions"]) == count
    (repo / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (repo / "state" / "sizings" / "d.yaml").write_text(
        yaml.safe_dump({"research": block, "requirement_register": {"rows": [
            {"id": "R1", "source_text": "ask words", "anchor": "relayed"},
        ]}}),
        encoding="utf-8",
    )
    ctx = _from_sizing(repo, "state/sizings/d.yaml")
    assert len(ctx["shape"]["segments"][0]["lists"]["questions"]) == count
    assert "gap: none" in (repo / ctx["brief"]).read_text(encoding="utf-8")


def test_unroutable_ue_question_is_skipped_and_reported_in_the_shape(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import research_emit

    monkeypatch.setattr(research_emit._ue_route, "route_for", lambda root, **k: "UE repo research cannot route: x declares no pre-planning provider")
    ctx = _setup(repo, scout_questions=[*_QS, {"text": "ue?", "target": "unreal", "need": "optional"}])
    assert [s["question"] for s in ctx["shape"]["skipped_targets"]] == [4]
    assert len(ctx["shape"]["scout_targets"]) == 3
