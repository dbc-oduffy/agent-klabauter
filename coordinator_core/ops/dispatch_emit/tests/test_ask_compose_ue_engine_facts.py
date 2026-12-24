"""compose_ask_script carries the UE engine-facts clause in plan-author, executor and review briefs only when served."""

from __future__ import annotations

import re

from coordinator_core.ops.dispatch_emit import ask_compose, prompt_fragments
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.ue_engine_facts import CITATION_CLAUSE, CITATION_MARK, CLAUSE
import pytest

_MARK = "your training data on UE5 APIs is stale"
_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


@pytest.fixture(autouse=True)
def _shipped_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    """The counts below hold for the script as it ships, with repeated prompt text hoisted to constants."""
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)


def _compose() -> str:
    return compose_ask_script(
        repo_root="REPO",
        prompt="add a thing",
        sizing_rel=None,
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda text: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        run_base_sha="a" * 40,
        **REVIEW_KW,
    )


def _shared_refs(script: str) -> int:
    """References to the one script constant that holds the clause: the shared prefix is emitted once and each brief head names it."""
    line_start = script.rfind("\nconst ", 0, script.index(_MARK)) + 1
    name = script[line_start:].split(None, 2)[1]
    return len(re.findall(rf"\b{name}\b", script)) - 1


def test_served_repo_briefs_carry_the_clause_in_each_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "ue_engine_facts_clause", lambda root: CLAUSE)
    script = _compose()
    assert script.count(_MARK) == 1
    assert _shared_refs(script) >= 2
    assert "project_engine_list_modules" in script


def test_served_compose_degrades_a_warming_search_and_never_aborts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run aa8623: the search bootstrap in a review brief must degrade, not abort, on `warming`."""
    monkeypatch.setattr(ask_compose, "ue_engine_facts_clause", lambda root: CLAUSE)
    script = _compose()
    assert script.count("search_degraded: <reason>") == script.count(_MARK) == 1
    assert script.count("never stop or abort the review") == script.count(_MARK)
    assert "ABORT: example-retrieval-repo" not in script


def test_unserved_repo_briefs_carry_no_clause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "ue_engine_facts_clause", lambda root: "")
    script = _compose()
    assert _MARK not in script
    assert "project_engine_session_primer" not in script


def test_unserved_compose_omits_every_clause_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "ue_engine_facts_clause", lambda root: "")
    script = _compose()
    assert "project_engine_list_modules" not in script
    assert "validate_ue_api" not in script


def test_real_reader_on_a_bare_repo_yields_no_clause() -> None:
    # "REPO" has no example-retrieval-repo index, so the real reader answers "" and nothing is emitted.
    assert _MARK not in _compose()


def test_citation_clause_rides_each_role_once_per_brief(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "ue_engine_facts_clause", lambda root: CLAUSE + "\n" + CITATION_CLAUSE)
    script = _compose()
    assert script.count(CITATION_MARK) == script.count(_MARK) >= 1


def test_unserved_compose_carries_no_citation_clause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "ue_engine_facts_clause", lambda root: "")
    assert CITATION_MARK not in _compose()
