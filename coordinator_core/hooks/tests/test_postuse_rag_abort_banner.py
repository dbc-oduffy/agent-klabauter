"""`hooks.example_retrieval_repo_abort_banner` against the plugin script's recorded answers."""

from __future__ import annotations

import json

import pytest

from coordinator_core.hooks.postuse_rag_abort_banner import _handler

P = "mcp__project-rag__"
STAMP = "[coordinator] "

MISS_EMPTY = (
    "example-retrieval-repo returned no data for a non-Unreal lookup: mcp__project-rag__project_symbol returned an "
    "EMPTY result ({\"results\": []}). This does NOT abort the task: retry the call once (pass repo=<the "
    "repo's registry key> if it was omitted), then Grep for literal text, and report the fallback to "
    "example-retrieval-repo as a gap."
)
SEMANTIC_FAILED = (
    "example-retrieval-repo semantic search is unavailable: mcp__project-rag__project_semantic_search FAILED (boom). "
    "This does NOT abort the task: use the structural lookups (project_symbol, project_referencers, "
    "project_symbol_callers, type hierarchy), Grep for literal text, and name the semantic-search gap in "
    "your report."
)
UE_EMPTY = (
    "EXAMPLE-RETRIEVAL-REPO GAP: example-retrieval-repo returned no data: mcp__project-rag__project_symbol returned an EMPTY "
    "result.\nCall: mcp__project-rag__project_symbol({\"name\": \"AActorThing\"})\nOutput: []\nThis call "
    "counts as an attempt and does not end your task; the engine alone decides any abort. Cite this exact "
    "call and output in your report as a gap. For an Unreal Engine fact do not answer from memory or "
    "training data: retry once, use another example-retrieval-repo layer or tool, and mark the claim UNVERIFIED if "
    "none answers. (A MetaHuman lookup needs source=unreal_5.8_plugin; a source=engine miss is a "
    "wrong-source error, retry with the right source.)"
)
TIMEOUT_FIRST = (
    "TIMEOUT UNDER LOAD: example-retrieval-repo is up and loaded but mcp__project-rag__project_symbol timed out "
    "(stage: graph; source: unknown). This is NOT an outage and NOT warming. Back off 3 seconds and retry "
    "this exact call ONCE: Call: mcp__project-rag__project_symbol({\"name\": \"x\"})\nOutput: "
    "{\"verdict\": \"timeout\", \"stalled_stage\": \"graph\", \"retry_after\": 3}\nIf the retry also times "
    "out, cite the call and output in your report as a gap and continue with another example-retrieval-repo layer or "
    "tool; never answer an Unreal Engine fact from memory or training data."
)
TIMEOUT_REPEAT = (
    "example-retrieval-repo returned no data for a non-Unreal lookup: mcp__project-rag__project_symbol returned an "
    "EMPTY result ({\"verdict\": \"timeout\", \"stalled_stage\": \"graph\", \"retry_after\": 3}). This does "
    "NOT abort the task: retry the call once (pass repo=<the repo's registry key> if it was omitted), then "
    "Grep for literal text, and report the fallback to example-retrieval-repo as a gap."
)
TIMEOUT_RESPONSE = {"content": [{"type": "text", "text": json.dumps(
    {"verdict": "timeout", "stalled_stage": "graph", "retry_after": 3})}]}


@pytest.fixture
def env(tmp_path):
    return {
        "CLAUDE_HOME": str(tmp_path),
        "CLAUDE_CONFIG_DIR": str(tmp_path / ".claude"),
        "COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings"),
    }


def _payload(env, tool, tool_input, **extra):
    base = {"session_id": "s", "hook_event_name": "PostToolUse", "tool_name": P + tool,
            "tool_input": tool_input, "env": env}
    return {**base, **extra}


def _run(payload):
    return _handler({"payload": payload})


def _expect(answer, text, event="PostToolUse"):
    assert answer == {"hookSpecificOutput": {"hookEventName": event, "additionalContext": STAMP + text}}


def _ledger(tmp_path, name="rag-call-ledger.jsonl"):
    path = tmp_path / "settings" / "state" / name
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_non_unreal_miss(env, tmp_path):
    _expect(_run(_payload(env, "project_symbol", {"name": "x"}, tool_response={"results": []})), MISS_EMPTY)
    assert [r["outcome"] for r in _ledger(tmp_path)] == ["down"]


def test_semantic_failure(env):
    payload = _payload(env, "project_semantic_search", {"query": "q"}, error="boom",
                       hook_event_name="PostToolUseFailure")
    _expect(_run(payload), SEMANTIC_FAILED, "PostToolUseFailure")


def test_unreal_miss_gets_gap_banner(env):
    _expect(_run(_payload(env, "project_symbol", {"name": "AActorThing"}, tool_response="[]")), UE_EMPTY)


def test_timeout_retries_once_then_reports(env):
    payload = _payload(env, "project_symbol", {"name": "x"}, tool_response=TIMEOUT_RESPONSE)
    _expect(_run(payload), TIMEOUT_FIRST)
    _expect(_run(payload), TIMEOUT_REPEAT)


@pytest.mark.parametrize("tool,tool_input,response", [
    ("project_symbol", {"name": "x"}, {"results": [1]}),
    ("project_health", {}, {}),
    ("project_symbol", {"name": "metahuman rig"}, "[]"),
])
def test_silent_branches(env, tool, tool_input, response):
    assert _run(_payload(env, tool, tool_input, tool_response=response)) == {}


@pytest.mark.parametrize("payload", [
    {"tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_response": "x"},
    {}, {"tool_name": 7}, "not a dict", None,
])
def test_unrelated_and_malformed_are_silent(env, tmp_path, payload):
    if isinstance(payload, dict):
        payload = {**payload, "env": env}
    assert _handler({"payload": payload}) == {}
    assert not (tmp_path / "settings").exists()


@pytest.mark.parametrize("command,stands_down", [
    ("python /other-plugin/hooks/x_abort_banner.py", True),
    ("python /coordinator/hooks/scripts/x_abort_banner.py", False),
])
def test_settings_registration_stand_down(env, tmp_path, command, stands_down):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps(
        {"hooks": {"PostToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}), encoding="utf-8")
    answer = _run(_payload(env, "project_symbol", {"name": "x"}, tool_response={"results": []}))
    assert (answer == {}) is stands_down
    assert len(_ledger(tmp_path)) == 1


@pytest.mark.parametrize("plugin,stands_down", [("other-plugin", True), ("coordinator", False)])
def test_plugin_registration_stand_down(env, tmp_path, plugin, stands_down):
    root = tmp_path / "installed" / plugin
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": plugin}), encoding="utf-8")
    (root / "hooks").mkdir()
    (root / "hooks" / "hooks.json").write_text(json.dumps(
        {"hooks": {"PostToolUseFailure": [{"hooks": [{"command": "x_abort_banner.py"}]}]}}), encoding="utf-8")
    (tmp_path / ".claude" / "plugins").mkdir(parents=True)
    (tmp_path / ".claude" / "plugins" / "installed_plugins.json").write_text(json.dumps(
        {"plugins": {f"{plugin}@m": [{"installPath": str(root)}]}}), encoding="utf-8")
    answer = _run(_payload(env, "project_symbol", {"name": "x"}, tool_response={"results": []}))
    assert (answer == {}) is stands_down


def test_declared_corpus_query_is_recorded(env, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".claude").mkdir()
    (repo / ".claude" / "corpus-first.json").write_text(
        json.dumps({"v": 1, "bands": ["docs"]}), encoding="utf-8")
    _run(_payload(env, "project_semantic_search", {"query": "q", "source": "docs_band"},
                  cwd=str(repo), tool_response={"results": []}))
    (row,) = _ledger(tmp_path, "corpus-first-ledger.jsonl")
    assert (row["declared_band"], row["empty"], row["query"]) == (True, True, "q")


def test_session_facts_come_from_the_payload_not_os_environ(env, tmp_path, monkeypatch):
    poison = tmp_path / "poison"
    poison.mkdir()
    (poison / "settings.json").write_text(json.dumps(
        {"hooks": {"PostToolUse": [{"hooks": [{"command": "x_abort_banner.py"}]}]}}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(poison))
    monkeypatch.setenv("CLAUDE_HOME", str(poison))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(poison / "settings"))
    _expect(_run(_payload(env, "project_symbol", {"name": "x"}, tool_response={"results": []})), MISS_EMPTY)
    assert not (poison / "settings").exists()
    assert len(_ledger(tmp_path)) == 1


def _split(env, tool, tool_input, response="[]"):
    return _run({**_payload(env, "", tool_input, tool_response=response), "tool_name": tool})


def _text(answer):
    return (answer.get("hookSpecificOutput") or {}).get("additionalContext", "")


@pytest.mark.parametrize("tool,tool_input,opening", [
    ("mcp__this-repo__symbol", {"name": "x"}, "example-retrieval-repo returned no data for a non-Unreal lookup"),
    ("mcp__this-repo__relations", {"name": "x", "query": "semantic"}, "example-retrieval-repo returned no data for a non-Unreal"),
    ("mcp__this-repo__search", {"query": "q"}, "example-retrieval-repo semantic search is unavailable"),
    ("mcp__reference-library__search", {"query": "q", "source": "unreal"}, "example-retrieval-repo semantic search is unavailable"),
    ("mcp__reference-library__symbol", {"name": "x", "source": "unreal"}, "EXAMPLE-RETRIEVAL-REPO GAP"),
    ("mcp__reference-library__symbol", {"name": "x", "source": "openusd"}, "example-retrieval-repo returned no data for a non-Unreal"),
])
def test_an_empty_answer_from_a_split_lookup_is_named(env, tmp_path, tool, tool_input, opening):
    text = _text(_split(env, tool, tool_input))
    assert text.startswith(STAMP + opening) and tool in text
    assert [r["outcome"] for r in _ledger(tmp_path)] == ["down"]


@pytest.mark.parametrize("tool", [
    "mcp__index-builder__build", "mcp__index-builder__job", "mcp__this-repo__status", "mcp__this-repo__doc_check",
    "mcp__reference-library__status",
])
def test_an_empty_answer_from_a_build_or_status_call_is_no_missing_data(env, tmp_path, tool):
    assert _split(env, tool, {}) == {}
    assert [r["outcome"] for r in _ledger(tmp_path)] == ["ok"]


def test_a_declared_query_on_the_reference_library_is_recorded(env, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".claude").mkdir()
    (repo / ".claude" / "corpus-first.json").write_text(json.dumps({"v": 1, "bands": ["docs"]}), encoding="utf-8")
    _run({**_payload(env, "", {"query": "q", "source": "docs_band"}, cwd=str(repo), tool_response={"results": []}),
          "tool_name": "mcp__reference-library__search"})
    (row,) = _ledger(tmp_path, "corpus-first-ledger.jsonl")
    assert (row["tool"], row["declared_band"], row["empty"]) == ("search", True, True)
