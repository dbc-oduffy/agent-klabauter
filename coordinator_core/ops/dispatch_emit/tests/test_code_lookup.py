from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit import code_lookup as cl


def _commit(root: Path, message: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    done = run_git([*identity, "commit", "--allow-empty", "--no-verify", "-m", message], cwd=str(root))
    assert done.returncode == 0, done.stderr
    return run_git(["rev-parse", "HEAD"], cwd=str(root)).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path):
    assert run_git(["init", "-q"], cwd=str(tmp_path)).returncode == 0
    first = _commit(tmp_path, "one")
    head = _commit(tmp_path, "two")
    return tmp_path, first, head


def _settings(root: Path, *lines: str) -> None:
    (root / "coordinator.local.md").write_text("\n".join(["---", *lines, "---", ""]), encoding="utf-8")


_ON = "code_lookup: engine_corpus_only"


def test_default_without_param_or_setting(repo):
    root, _, _ = repo
    assert cl.resolve(root, None) == cl.CodeLookup("example_retrieval_repo_first", None, "default")


def test_param_string_pins_head(repo):
    root, _, head = repo
    assert cl.resolve(root, "engine_corpus_only") == cl.CodeLookup("engine_corpus_only", head, "param")


def test_param_commit_stored_as_full_sha(repo):
    root, first, _ = repo
    got = cl.resolve(root, {"mode": "engine_corpus_only", "commit": first[:10]})
    assert got.commit == first


def test_repo_setting_with_and_without_commit(repo):
    root, first, head = repo
    _settings(root, _ON)
    assert cl.resolve(root, None) == cl.CodeLookup("engine_corpus_only", head, "repo")
    _settings(root, _ON, f"code_lookup_commit: {first[:12]}")
    assert cl.resolve(root, None) == cl.CodeLookup("engine_corpus_only", first, "repo")


def test_param_agrees_with_repo_commit(repo):
    root, first, _ = repo
    _settings(root, _ON, f"code_lookup_commit: {first}")
    got = cl.resolve(root, {"mode": "engine_corpus_only", "commit": first[:8]})
    assert got == cl.CodeLookup("engine_corpus_only", first, "param")
    assert cl.resolve(root, "engine_corpus_only").commit == first


def test_param_turns_on_over_a_rag_first_repo(repo):
    root, _, _ = repo
    _settings(root, "code_lookup: example_retrieval_repo_first")
    assert cl.resolve(root, "engine_corpus_only").mode == "engine_corpus_only"


@pytest.mark.parametrize(
    "param",
    [
        "web_only",
        "",
        7,
        {"commit": "HEAD"},
        {"mode": "engine_corpus_only", "extra": 1},
        {"mode": "engine_corpus_only", "commit": ""},
        {"mode": "engine_corpus_only", "commit": "no-such-rev"},
        {"mode": "engine_corpus_only", "commit": "--all"},
    ],
)
def test_bad_param_raises(repo, param):
    with pytest.raises(ValueError):
        cl.resolve(repo[0], param)


@pytest.mark.parametrize("line", [f"# {_ON}", "old_code_lookup: x", "note: code_lookup: off"])
def test_a_comment_or_another_key_is_not_the_setting(repo, line):
    _settings(repo[0], line)
    assert cl.resolve(repo[0], None).source == "default"
    _settings(repo[0], line, 'code_lookup: "engine_corpus_only"  # on')
    assert cl.resolve(repo[0], None).source == "repo"


def test_marked_commit_needs_the_whole_line():
    line = cl.brief_line(cl.CodeLookup("engine_corpus_only", "a" * 40, "param"))
    assert cl.marked_commit(f"task\n\n{line}\n") == "a" * 40
    assert cl.marked_commit(f"the brief says `{line}`") is None
    assert cl.marked_commit(f"{cl.CODE_LOOKUP_MARK} is the mark") is None


@pytest.mark.parametrize(
    "lines",
    [("code_lookup: off",), (_ON, "code_lookup_commit: no-such-rev")],
)
def test_bad_repo_setting_raises(repo, lines):
    _settings(repo[0], *lines)
    with pytest.raises(ValueError):
        cl.resolve(repo[0], None)


def test_unreadable_settings_file_raises(repo):
    (repo[0] / "coordinator.local.md").mkdir()
    with pytest.raises(ValueError, match="cannot be read"):
        cl.resolve(repo[0], None)


def test_byte_order_mark_does_not_drop_the_setting(repo):
    (repo[0] / "coordinator.local.md").write_text(f"---\n{_ON}\n---\n", encoding="utf-8-sig")
    with pytest.raises(ValueError, match="byte-order"):
        cl.resolve(repo[0], None)


def test_run_cannot_loosen_repo_mode_or_commit(repo):
    root, first, head = repo
    _settings(root, _ON, f"code_lookup_commit: {first}")
    with pytest.raises(ValueError, match="loosen"):
        cl.resolve(root, "example_retrieval_repo_first")
    with pytest.raises(ValueError, match="differs"):
        cl.resolve(root, {"mode": "engine_corpus_only", "commit": head})


def test_unresolvable_head_raises(tmp_path):
    assert run_git(["init", "-q"], cwd=str(tmp_path)).returncode == 0
    with pytest.raises(ValueError):
        cl.resolve(tmp_path, "engine_corpus_only")


def test_brief_line():
    line = cl.brief_line(cl.CodeLookup("engine_corpus_only", "a" * 40, "param"))
    assert line.startswith(cl.CODE_LOOKUP_MARK)
    assert f"no example-retrieval-repo for this repo's code; use git grep and git show at {'a' * 40}" in line
    assert 'search_scope="unreal"' in line
    assert "outranks" in line


@pytest.mark.parametrize(
    "tool, args",
    [
        ("project_engine_examples", {"topic": "x"}),
        ("mcp__project-rag__project_engine_symbol_graph", {"symbol": "x", "project_root": "/r"}),
        ("mcp__project_rag__project_rag_instructions", {}),
        ("mcp__project-rag__project_semantic_search", {"query": "q", "search_scope": "unreal"}),
        ("project_symbol", {"symbol_name": "X", "search_scope": "domain"}),
        ("project_symbol_brief", {"symbol_name": "X", "source": "engine"}),
        ("project_code_outline", {"file": "a.h", "source": "unreal_5.8_runtime"}),
        ("project_cpp_symbol", {"symbol_name": "X", "source": "unreal", "repo": None}),
        ("project_band_fetch", {"source": "ue_docs", "doc_id": "1"}),
        ("project_semantic_search", {"query": "q", "bands": ["unreal_5.8", "ue_docs"]}),
        ("mcp__reference-library__search", {"query": "q", "source": "unreal"}),
        ("mcp__reference_library__relations", {"name": "X", "source": "unreal_5.8_plugin"}),
        ("mcp__reference-library__outline", {"path": "a.h", "source": "engine", "repo": None}),
        ("mcp__reference-library__read", {"path": "a.md", "source": "ue_docs"}),
        ("mcp__reference-library__symbol", {"name": "X", "source": "unreal"}),
        ("mcp__reference-library__status", {"help": "sources"}),
    ],
)
def test_allowed_calls(tool, args):
    assert cl.withheld_reason(tool, args) is None


@pytest.mark.parametrize(
    "tool, args",
    [
        ("project_file", {"file_path": "a", "source": "unreal"}),
        ("project_rag_blended_query", {"search_scope": "unreal"}),
        ("project_referencers", {}),
        ("some_new_tool", {}),
        ("mcp__other__project_symbol", {"source": "unreal"}),
        ("project_symbol", {"symbol_name": "X"}),
        ("project_symbol", None),
        ("project_symbol", {"search_scope": "project"}),
        ("project_symbol", {"search_scope": "both"}),
        ("project_symbol", {"search_scope": "both", "source": "unreal"}),
        ("project_symbol", {"source": "project"}),
        ("project_symbol", {"source": "my-repo"}),
        ("project_symbol", {"source": "project", "search_scope": "unreal"}),
        ("project_symbol", {"source": ""}),
        ("project_semantic_search", {"bands": []}),
        ("project_semantic_search", {"bands": ["unreal", "project"]}),
        ("project_semantic_search", {"bands": "unreal"}),
        ("project_semantic_search", {"search_scope": "unreal", "repo": "repos.x"}),
        ("project_semantic_search", {"search_scope": "unreal", "project_root": "/r"}),
        ("project_semantic_search", {"search_scope": "unreal", "own_repo_only": True}),
        ("project_band_search", {"source": "unreal", "repo": "repos.x"}),
        ("mcp__this-repo__search", {"query": "q", "source": "unreal"}),
        ("mcp__this_repo__read", {"path": "a"}),
        ("mcp__this-repo__status", {"help": "x"}),
        ("mcp__index-builder__build", {"source": "unreal"}),
        ("mcp__reference-library__search", {"query": "q"}),
        ("mcp__reference-library__search", None),
        ("mcp__reference-library__search", {"query": "q", "search_scope": "unreal"}),
        ("mcp__reference-library__search", {"query": "q", "source": "openusd"}),
        ("mcp__reference-library__search", {"query": "q", "source": "unreal_5.8,project"}),
        ("mcp__reference-library__search", {"query": "q", "source": ["unreal"]}),
        ("mcp__reference-library__search", {"query": "q", "source": "unreal", "repo": "repos.x"}),
        ("mcp__reference-library__search", {"query": "q", "source": "unreal", "project_root": "/r"}),
        ("mcp__reference-library__symbol", {"file": "a.cpp", "line": 3, "source": "unreal"}),
        ("mcp__reference-library__status", {}),
        ("mcp__reference-library__status", {"help": " "}),
        ("mcp__reference-library__status", {"help": "x", "source": "unreal"}),
        ("mcp__reference-library__unreal_upgrade", {"source": "unreal"}),
        ("mcp__reference-library__new_tool", {"source": "unreal"}),
        ("mcp__project-rag__read", {"path": "a", "source": "unreal"}),
    ],
)
def test_withheld_calls(tool, args):
    reason = cl.withheld_reason(tool, args)
    assert reason and "git grep" in reason


def test_unprefixed_engine_tools_are_denied_to_headless_workers():
    for name in ("engine_domain_status", "query_type_hierarchy", "validate_cpp_file", "validate_specifiers",
                 "validate_ue_api"):
        assert name in cl.REPO_REACHING_TOOLS and name not in cl.ENGINE_ONLY_TOOLS
    assert "project_engine_domain_status" not in cl.ENGINE_ONLY_TOOLS


def test_tool_lists_are_disjoint_and_cover_the_headless_grant():
    from coordinator_core.ops.workflow_fire.headless_agents import CLAUDE_WORKER_RAG_TOOLS

    engine, reaching = set(cl.ENGINE_ONLY_TOOLS), set(cl.REPO_REACHING_TOOLS)
    assert not engine & reaching
    assert {t.rsplit("__", 1)[1] for t in CLAUDE_WORKER_RAG_TOOLS} <= engine | reaching
    assert all(cl.withheld_reason(t, {}) is None for t in engine)
    assert all(cl.withheld_reason(t, {}) for t in reaching)
