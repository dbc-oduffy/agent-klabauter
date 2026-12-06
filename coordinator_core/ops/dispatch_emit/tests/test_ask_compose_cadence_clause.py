"""The ask composer's example-retrieval-repo brief line carries the UE cadence clause on a UE tier only."""

from __future__ import annotations

from coordinator_core.bash_guards import _rag_serving
from coordinator_core.ops.dispatch_emit import emit, rag_use

_ROLES = {"ue_cadence": {"window_tool_calls": 9, "min_rag_calls": 2}}


def _serve(monkeypatch, tier: str) -> None:
    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: True)
    monkeypatch.setattr(rag_use, "load_gated_roles", lambda *a, **k: _ROLES)
    monkeypatch.setattr(rag_use, "rag_tier", lambda root, **kw: tier)


def test_ue_tier_brief_line_and_preamble_carry_the_clause_once(tmp_path, monkeypatch):
    _serve(monkeypatch, "ue")
    line = emit._example_retrieval_repo_brief_line(tmp_path)
    assert line.startswith(emit._EXAMPLE_RETRIEVAL_REPO_LINE_MARK) and line.count("every window of 9 tool calls") == 1
    assert "at least 2 " in line
    assert emit._with_example_retrieval_repo_line("pre", tmp_path).count("every window of 9 tool calls") == 1


def test_rag_tier_brief_line_has_no_clause(tmp_path, monkeypatch):
    _serve(monkeypatch, "rag")
    line = emit._example_retrieval_repo_brief_line(tmp_path)
    assert line.startswith(emit._EXAMPLE_RETRIEVAL_REPO_LINE_MARK) and "every window of" not in line
