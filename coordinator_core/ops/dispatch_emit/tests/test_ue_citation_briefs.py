"""Plan-emitted executor and reviewer briefs, and pipeline workers, carry the cite-every-UE-fact clause once on a UE repo with example-game-repo."""

from __future__ import annotations

import json

import pytest

from coordinator_core.bash_guards import _rag_serving
from coordinator_core.ops.dispatch_emit import emit, pipeline_compose, rag_use
from coordinator_core.ops.dispatch_emit.emit import emit_script
from coordinator_core.ops.dispatch_emit.ue_engine_facts import CITATION_CLAUSE, CITATION_MARK

from .conftest import REVIEW_KW


def _plan_file(tmp_path):
    out = ""
    for row_id in ("R1", "R2-tune"):
        out += (
            f"- id: {row_id}\n  title: t{row_id}\n  change_kind: doc-edit\n"
            f"  surface: docs/x/{row_id}.md\n  writes:\n    - docs/x/{row_id}.md\n"
            f"  queue_scope: project\n  disposition: open\n  body: |\n    Do {row_id}.\n"
        )
    path = tmp_path / "p.md"
    path.write_text(
        '---\ntitle: "p"\nsizing_object: null\n---\n\n# p\n\n## Goal\n\ng\n\n'
        f"## Tasks\n\n```yaml plan-tasks\n{out}```\n",
        encoding="utf-8",
    )
    return path


def _repo(tmp_path, monkeypatch, *, ue: bool, example_game_repo: bool):
    repo = tmp_path / "repo"
    repo.mkdir()
    if ue:
        (repo / "Game.uproject").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(rag_use, "example_game_repo_installed", lambda *a, **k: example_game_repo)
    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: False)
    return repo


def _script(tmp_path, monkeypatch, *, ue=True, example_game_repo=True) -> str:
    repo = _repo(tmp_path, monkeypatch, ue=ue, example_game_repo=example_game_repo)
    return emit_script(_plan_file(tmp_path), repo_root=repo, **REVIEW_KW)


def _json_form(text: str) -> str:
    return json.dumps(text)[1:-1]


def test_ue_repo_with_example_game_repo_carries_the_clause_in_the_script(tmp_path, monkeypatch):
    script = _script(tmp_path, monkeypatch)
    assert CITATION_MARK in script


def test_clause_reaches_executor_and_reviewer_prompts(tmp_path, monkeypatch):
    script = _script(tmp_path, monkeypatch)
    assert "R2-tune" in script
    full = script.count(CITATION_MARK)
    assert full >= 2

    off = tmp_path / "off"
    off.mkdir()
    monkeypatch.setattr(emit, "ue_engine_facts_clause", lambda root: "")
    assert _script(off, monkeypatch).count(CITATION_MARK) < full


def test_the_clause_is_not_doubled_in_one_preamble(tmp_path, monkeypatch):
    once = _script(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    twice = emit_script(
        _plan_file(tmp_path), repo_root=repo, preamble=CITATION_CLAUSE, **REVIEW_KW
    )
    assert twice.count(CITATION_CLAUSE) <= once.count(CITATION_CLAUSE)


@pytest.mark.parametrize("ue,example-game-repo", [(False, True), (True, False), (False, False)])
def test_non_ue_or_no_example_game_repo_composes_without_the_clause(tmp_path, monkeypatch, ue, example_game_repo):
    script = _script(tmp_path, monkeypatch, ue=ue, example_game_repo=example_game_repo)
    assert CITATION_MARK not in script


def test_pipeline_revisions_carry_the_clause_after_the_rag_line(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch, ue=True, example_game_repo=True)
    decl = pipeline_compose._revisions_decl("run", str(repo), str(repo))
    assert _json_form(CITATION_CLAUSE) in decl
    assert decl.count(CITATION_MARK) == 1


def test_pipeline_revisions_without_a_root_or_example_game_repo_carry_none(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch, ue=True, example_game_repo=False)
    assert CITATION_MARK not in pipeline_compose._revisions_decl("run", str(repo), str(repo))
    assert CITATION_MARK not in pipeline_compose._revisions_decl("run", str(repo), None)
