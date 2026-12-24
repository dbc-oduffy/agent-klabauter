"""Composer under `code_lookup`: engine-corpus-only replaces the example-retrieval-repo line and drops prefetch and belts."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.bash_guards import _rag_serving
from coordinator_core.ops.dispatch_emit import pipeline_compose as pc
from coordinator_core.ops.dispatch_emit.code_lookup import CODE_LOOKUP_MARK, CodeLookup
from coordinator_core.ops.dispatch_emit.tests.pipeline_graph import agent_graph
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose_research_belts import (
    CLOSE,
    KW,
    _Defs,
    _belts,
    _decl,
    _plugin,
    _segment,
)

SHA = "a" * 40
ONLY = CodeLookup(mode="engine_corpus_only", commit=SHA, source="param")
FIRST = CodeLookup(mode="example_retrieval_repo_first", commit=None, source="default")
FORBIDDEN = (
    "example-retrieval-repo-first", "EXAMPLE-RETRIEVAL-REPO-FIRST", "example-retrieval-repo repo key", "cadence: ", "rag-prefetch", "_ragBlock",
    "_beltLeg", "pre-planning-research", "end-of-run-research", "run the same questions against the project itself",
    "never skip the project pass",
)


@pytest.fixture
def ue_repo(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: True)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "coordinator.local.md").write_text("---\nproject_type: unreal-engine\n---\n", encoding="utf-8")
    return repo


def _compose(repo: Path, code_lookup, *, belts=None) -> str:
    return pc.compose_chain_script(
        [_segment(), _segment("beta")], next_action=CLOSE, rag_root=str(repo), belts=belts or _belts(),
        code_lookup=code_lookup, **KW,
    )


def _assert_engine_only(script: str) -> None:
    for text in FORBIDDEN:
        assert text not in script, text
    assert f"{CODE_LOOKUP_MARK} There is no example-retrieval-repo for this repo's code" in script
    assert f"git grep and git show at {SHA}" in script
    stages = len(agent_graph(script)) - script.count("label: 'research-close'")
    assert script.count("(RELAY + REVISIONS") == stages


def test_default_policies_leave_the_script_byte_identical(ue_repo):
    plain = pc.compose_chain_script(
        [_segment(), _segment("beta")], next_action=CLOSE, rag_root=str(ue_repo), belts=_belts(), **KW
    )
    assert _compose(ue_repo, None) == plain
    assert _compose(ue_repo, FIRST) == plain
    assert "_beltLeg" in plain and "rag-prefetch" in plain


def test_engine_only_chain_has_no_repo_lookup_prompt_prefetch_or_belt(ue_repo):
    _assert_engine_only(_compose(ue_repo, ONLY))


def test_engine_only_holds_in_every_split_part(ue_repo, monkeypatch):
    whole = len(_compose(ue_repo, ONLY).encode("utf-8"))
    monkeypatch.setattr(pc, "WORKFLOW_SCRIPT_CAP_BYTES", whole - 1)
    parts = pc.compose_chain_parts(
        [_segment(), _segment("beta")], next_action=CLOSE, rag_root=str(ue_repo), belts=_belts(),
        code_lookup=ONLY, **KW,
    )
    assert len(parts) == 2
    for part in parts:
        _assert_engine_only(part.script)


def test_engine_only_states_its_line_on_an_unserved_repo(ue_repo, monkeypatch):
    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: False)
    script = pc.compose_pipeline_script(*_segment(), code_lookup=ONLY, **KW)
    assert CODE_LOOKUP_MARK in script


def test_engine_only_owes_no_belt_on_a_ue_repo_at_m(ue_repo, tmp_path):
    ue = [{"kind": "ue-territory"}]
    plug = _plugin(tmp_path, "zed", **{"pre-planning-stage.json": _decl("zed", "probe", "M", ue)})

    def resolve(code_lookup):
        return pc.resolve_research_belts(
            ue_repo.as_posix(), sizing_rel="s.yaml", tshirt="M", roots=[plug],
            defs=_Defs({"zed:probe": {"model": "sonnet"}}), code_lookup=code_lookup,
        )

    owed = resolve(None)
    assert owed is not None and owed.mandatory and [p["plugin"] for p in owed.pre] == ["zed"]
    assert resolve(FIRST) == owed
    assert resolve(ONLY) is None
