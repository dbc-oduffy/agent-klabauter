"""rag_servers: one name list, and every place that must spell it out for itself agrees with it."""

from __future__ import annotations

import importlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

from coordinator_core import rag_servers as rs
from coordinator_core.hooks import event_dispatch as ed

_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("name,call,registered", [
    ("mcp__project-rag__project_symbol", ("project-rag", "project_symbol"), True),
    ("mcp__project_rag__project_symbol", ("project-rag", "project_symbol"), False),
    ("mcp__this-repo__read", ("this-repo", "read"), True),
    ("mcp__this_repo__read", ("this-repo", "read"), False),
    ("mcp__reference-library__search", ("reference-library", "search"), True),
    ("mcp__index_builder__build", ("index-builder", "build"), False),
    ("mcp__this-repository__read", None, False),
    ("mcp__github__search", None, False),
    ("read", None, False),
    (None, None, False),
])
def test_a_tool_name_splits_into_the_registered_server_and_the_bare_tool(name, call, registered):
    assert rs.split_tool(name) == call
    assert rs.split_registered_tool(name) == (call if registered else None)


@pytest.mark.parametrize("call,arguments,engine", [
    (("reference-library", "search"), {"source": "unreal"}, True),
    (("reference-library", "search"), {"query": "q"}, True),
    (("reference-library", "search"), {"source": "openusd"}, False),
    (("reference-library", "status"), {}, False),
    (("this-repo", "search"), {"source": "unreal"}, False),
    (None, {}, False),
])
def test_only_a_reference_lookup_on_an_unreal_source_is_an_engine_reference(call, arguments, engine):
    assert rs.is_engine_reference(call, arguments) is engine


def _names_in(matcher: str) -> set[str]:
    return {f"mcp__{name}__x" for name in rs.SPELLINGS if re.fullmatch(matcher, f"mcp__{name}__x")}


def test_every_hook_row_on_the_code_index_covers_every_server():
    every = {f"mcp__{name}__x" for name in rs.SPELLINGS}
    registered = {f"{prefix}x" for prefix in rs.TOOL_PREFIXES}
    ops = {
        ("PreToolUse", "hooks.guard_engine_corpus_only"): every,
        ("PreToolUse", "hooks.guard_corpus_first"): every,
        ("PostToolUse", "hooks.example_retrieval_repo_abort_banner"): registered,
        ("PostToolUseFailure", "hooks.example_retrieval_repo_abort_banner"): registered,
    }
    for (event, op), expected in ops.items():
        assert {tool for tool in every if op in ed.ops_for(event, tool)} == expected, (event, op)
    rows = json.loads((_ROOT / "coordinator_core/hooks/hooks_json_op_map.json").read_text(encoding="utf-8"))["rows"]
    mapped = [row for row in rows if "project-rag" in str(row.get("matcher"))]
    assert len(mapped) == 3
    for row in mapped:
        assert _names_in(row["matcher"]) == ops[(row["event"], row["op"])], row["script"]


def test_the_codex_bridge_sends_every_server_s_results_to_the_engine():
    path = _ROOT / "coordinator" / "bin" / "unimatrix-codex-hook-mcp.py"
    spec = importlib.util.spec_from_file_location("codex_hook_mcp_under_test", path)
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    consumers = bridge._POST_TOOL_ENGINE_CONSUMERS
    assert all(consumers.fullmatch(f"mcp__{name}__x") for name in rs.SPELLINGS)
    assert not consumers.fullmatch("mcp__github__search")


@pytest.mark.parametrize("module,constant", [
    ("bash_guards._rewrite_support", "_EXAMPLE_RETRIEVAL_REPO_HINT"),
    ("bash_guards.guard_recursive_grep_repo_root", "_ADVICE"),
    ("bash_guards.rewrite_repo_root_search", "ADVISORY"),
    ("hooks.guard_grep_tool_scope", "_DENY_TEXT"),
    ("hooks.postuse_rag_abort_banner", "ADVISORY"),
    ("hooks.preuse_search_dispatch", "_GENERAL_ADVICE"),
    ("hooks.subagent_start_unreal_training_notice", "QUERY_POINTER"),
    ("hooks.ue_knowledge_distrust", "_RAG_LOOKUP_SENTENCE"),
    ("ops.dispatch_emit.pipeline_compose", "_RAG_PREFETCH_TASK"),
    ("ops.dispatch_emit.rag_health", "NEXT_ACTION"),
    ("ops.dispatch_emit.research_belt_legs", "SPRAY_CLAUSE"),
    ("ops.dispatch_emit.semantic_search_prevet", "PREVET_SEARCH_RULE"),
    ("ops.dispatch_emit.ue_engine_facts", "CLAUSE"),
    ("ops.dispatch_emit.ue_mandatory_belt", "RAG_MANDATE"),
    ("orientation.regenerate_cache", "_TRUST_CAVEAT_TMPL"),
])
def test_agent_text_names_no_tool_that_only_one_registration_lists(module, constant):
    """The Unreal addon's `project_engine_*` tools keep their names on `this-repo`, so a text may name them."""
    text = getattr(importlib.import_module(f"coordinator_core.{module}"), constant)
    assert re.findall(r"mcp__|project_(?!engine_)[a-z]\w*|engine_domain_status", text) == []
