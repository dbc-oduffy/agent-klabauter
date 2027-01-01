"""hooks.guard_corpus_first gives the answers recorded from the plugin's guard-corpus-first.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import guard_corpus_first as op

_WEB = (
    "CORPUS-FIRST: search project_semantic_search source=engine first; "
    "an empty result on this topic ends this guidance."
)
_CORPUS = "CORPUS-FIRST: Pass source=engine."
_SEARCH = "mcp__project-rag__project_semantic_search"


def _answer(text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "corpus-first.json").write_text(
        json.dumps({
            "v": 1, "bands": ["engine"], "topic_terms": ["niagara"],
            "doc_hosts": ["docs.example.com"], "remedy": "Pass source=engine.",
            "entry_point": "project_semantic_search source=engine",
        }),
        encoding="utf-8",
    )
    return tmp_path


def _fire(repo: Path, tool: str, tool_input: dict, **extra: object) -> dict:
    env = {"COORDINATOR_SETTINGS_HOME": str(repo / "settings")}
    payload = {
        "session_id": "s1", "cwd": str(repo), "tool_name": tool,
        "tool_input": tool_input, "env": env, **extra,
    }
    return op._handler({"payload": payload})


def _ledger(base: Path, query: str) -> None:
    path = base / "state" / "corpus-first-ledger.jsonl"
    path.parent.mkdir(parents=True)
    row = {"v": 1, "session_id": "s1", "query": query, "declared_band": True, "empty": True}
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    "tool,tool_input,text",
    [
        ("WebSearch", {"query": "niagara ribbon"}, _WEB),
        ("WebFetch", {"url": "https://docs.example.com/x", "prompt": "p"}, _WEB),
        ("Workflow", {"name": "deep-research", "args": "niagara on the web"}, _WEB),
        ("Agent", {"subagent_type": "coordinator:lean-web", "prompt": "niagara"}, _WEB),
        (_SEARCH, {"query": "niagara"}, _CORPUS),
    ],
)
def test_declared_topic_is_guided_and_logged(repo: Path, tool: str, tool_input: dict, text: str) -> None:
    assert _fire(repo, tool, tool_input) == _answer(text)
    log = (repo / ".coordinator-local" / "hook-friction.jsonl").read_text(encoding="utf-8")
    assert json.loads(log)["deny_text"] == text


@pytest.mark.parametrize(
    "tool,tool_input",
    [
        ("WebSearch", {"query": "sourdough"}),
        (_SEARCH, {"query": "niagara", "source": "engine-5"}),
        ("Workflow", {"name": "engine-ask", "args": "niagara on the web"}),
        ("Read", {"file_path": "niagara"}),
    ],
)
def test_unrelated_call_is_silent(repo: Path, tool: str, tool_input: dict) -> None:
    assert _fire(repo, tool, tool_input) == {}


def test_an_empty_declared_query_ends_the_web_guidance(repo: Path) -> None:
    _ledger(repo / "settings", "niagara ribbon width")
    assert _fire(repo, "WebSearch", {"query": "niagara ribbon"}) == {}


def test_no_declaration_is_silent(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    assert _fire(tmp_path, "WebSearch", {"query": "niagara"}) == {}


@pytest.mark.parametrize("payload", ["junk", {"payload": []}, {"tool_name": "WebSearch", "tool_input": "x"}])
def test_malformed_payload_is_silent(payload: object) -> None:
    assert op._handler(payload) == {}


def test_settings_home_comes_from_payload_env_not_os_environ(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ledger(repo / "ambient", "niagara ribbon width")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(repo / "ambient"))
    assert _fire(repo, "WebSearch", {"query": "niagara ribbon"}) == _answer(_WEB)


@pytest.mark.parametrize("tool", [
    "mcp__reference-library__search", "mcp__reference_library__search", "mcp__this-repo__search",
])
def test_the_split_servers_search_is_guided_like_the_old_one(repo: Path, tool: str) -> None:
    assert _fire(repo, tool, {"query": "niagara"}) == _answer(_CORPUS)
    assert _fire(repo, tool, {"query": "niagara", "source": "engine-5"}) == {}


@pytest.mark.parametrize("tool", ["mcp__github__search", "mcp__index-builder__build", "mcp__this-repo__read"])
def test_a_tool_that_searches_no_corpus_is_not_guided(repo: Path, tool: str) -> None:
    assert _fire(repo, tool, {"query": "niagara"}) == {}
