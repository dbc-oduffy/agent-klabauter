"""hooks.guard_engine_corpus_only: a marked worker loses repo-reaching example-retrieval-repo; everyone else is untouched."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import event_dispatch as ed
from coordinator_core.hooks import guard_engine_corpus_only as g
from coordinator_core.ops.dispatch_emit.code_lookup import CODE_LOOKUP_MARK, CodeLookup, brief_line

SHA = "b" * 40
MARKED = "Do the stage.\n\n" + brief_line(CodeLookup("engine_corpus_only", SHA, "param"))
COLLECTOR = "python -m example_retrieval_repo_ue_addon.research_belts collect --calls calls.json --out envelopes.json"
REPO_CALL = ("mcp__project-rag__project_semantic_search", {"query": "q", "source": "project"})


def _payload(tmp_path: Path, tool: str, tool_input: dict, prompt: str | None = MARKED, agent_id: str = "abc123") -> dict:
    """The payload shape a Workflow worker sends (the workflow.fire route included): the parent session's
    transcript plus the agent id, the worker's own transcript sitting under `subagents/workflows/`."""
    session = tmp_path / "sess.jsonl"
    if prompt is not None:
        spawn = tmp_path / "sess" / "subagents" / "workflows" / "wf_1" / f"agent-{agent_id}.jsonl"
        spawn.parent.mkdir(parents=True, exist_ok=True)
        spawn.write_text(json.dumps({"type": "user", "message": {"content": prompt}}) + "\n", encoding="utf-8")
    return {
        "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input,
        "transcript_path": str(session), "agent_id": agent_id, "cwd": str(tmp_path),
    }


def _decision(envelope: dict) -> str:
    return (envelope.get("hookSpecificOutput") or {}).get("permissionDecision") or ""


@pytest.mark.parametrize("tool,tool_input", [
    REPO_CALL,
    ("mcp__project_rag__project_file", {"path": "a.cpp"}),
    ("Bash", {"command": COLLECTOR}),
    ("Bash", {"command": "example-retrieval-repo query x"}),
    ("Bash", {"command": "cd /tmp && timeout 60 /opt/bin/project-rag-cli search x"}),
    ("Bash", {"command": "PYTHONUTF8=1 python3 -m example_retrieval_repo.cli search x"}),
    ("Bash", {"command": "bash -lc 'example-retrieval-repo status'"}),
    ("Bash", {"command": "timeout -s KILL 60 example-retrieval-repo query x"}),
    ("Bash", {"command": "sudo -u bob example-retrieval-repo query x"}),
    ("Bash", {"command": 'x="$(example-retrieval-repo query x)"'}),
    ("Bash", {"command": 'x="`example-retrieval-repo query x`"'}),
    ("Bash", {"command": "eval 'example-retrieval-repo q'"}),
    ("Bash", {"command": "bash -ec 'example-retrieval-repo q'"}),
    ("Bash", {"command": "find . -exec example-retrieval-repo q \\;"}),
    ("Bash", {"command": "stdbuf -oL example-retrieval-repo q"}),
    ("Bash", {"command": "uv run --with a example-retrieval-repo q"}),
    ("PowerShell", {"command": '& "C:\\tools\\example-retrieval-repo.exe" query x'}),
])
def test_marked_worker_is_denied_after_the_guard_level_clamp(tmp_path, tool, tool_input):
    out = g._handler(_payload(tmp_path, tool, tool_input))
    assert _decision(out) == "deny"
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert f"git grep and git show at {SHA}" in reason


@pytest.mark.parametrize("tool,tool_input", [
    ("mcp__project-rag__project_semantic_search", {"query": "q", "source": "unreal"}),
    ("mcp__project-rag__project_engine_examples", {"symbol": "A"}),
    ("Bash", {"command": f"git grep -n example-retrieval-repo {SHA} -- src"}),
    ("Bash", {"command": f"git show {SHA}:example_retrieval_repo/a.py"}),
    ("Bash", {"command": f"git log --grep 'python -m example_retrieval_repo' {SHA}"}),
    ("Bash", {"command": "ls example-retrieval-repo"}),
    ("Read", {"file_path": "a"}),
])
def test_marked_worker_keeps_engine_calls_and_git_reads(tmp_path, tool, tool_input):
    assert _decision(g._handler(_payload(tmp_path, tool, tool_input))) == ""


def test_unmarked_worker_and_main_session_are_untouched(tmp_path):
    assert _decision(g._handler(_payload(tmp_path, *REPO_CALL, prompt="Do the stage."))) == ""
    quoted = f"Review the line `{CODE_LOOKUP_MARK}` in the diff."
    assert _decision(g._handler(_payload(tmp_path, *REPO_CALL, prompt=quoted))) == ""
    main = _payload(tmp_path, *REPO_CALL, prompt=None)
    del main["agent_id"]
    (tmp_path / "coordinator.local.md").write_text("---\ncode_lookup: engine_corpus_only\n---\n", encoding="utf-8")
    assert _decision(g._handler(main)) == ""


def test_an_unmarked_worker_s_command_is_never_parsed(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "_command_reaches", lambda _c: pytest.fail("parsed"))
    assert _decision(g._handler(_payload(tmp_path, "Bash", {"command": "example-retrieval-repo q"}, prompt="Do it."))) == ""
    assert _decision(g._handler(_payload(tmp_path, "Bash", {"command": "ls " * 1000}))) == ""


def test_unreadable_prompt_follows_the_repo_setting(tmp_path, monkeypatch):
    payload = _payload(tmp_path, *REPO_CALL, prompt=None, agent_id="zzz999")
    assert _decision(g._handler(payload)) == ""
    monkeypatch.setattr(g, "resolve", lambda root, param: CodeLookup("engine_corpus_only", SHA, "repo"))
    assert _decision(g._handler(payload)) == "deny"


def test_a_repo_that_opts_out_denies_every_subagent_rag_call_and_nothing_else(tmp_path):
    engine = ("mcp__project-rag__project_engine_examples", {"symbol": "A"})
    shell = ("Bash", {"command": "example-retrieval-repo query x"})
    (tmp_path / ".git").mkdir()
    (tmp_path / "sub").mkdir()
    settings = tmp_path / "coordinator.local.md"
    for value, expected in (("off", "deny"), ("on", "")):
        settings.write_text(f"---\nworkflow_project_rag: {value}\n---\n", encoding="utf-8")
        for call in (REPO_CALL, engine, shell):
            payload = {**_payload(tmp_path, *call, prompt="Do it."), "cwd": str(tmp_path / "sub")}
            assert _decision(g._handler(payload)) == expected
            del payload["agent_id"]
            assert _decision(g._handler(payload)) == ""
    settings.write_text("---\nworkflow_project_rag: off\n---\n", encoding="utf-8")
    for command in ("git status", "git grep example-retrieval-repo"):
        assert _decision(g._handler(_payload(tmp_path, "Bash", {"command": command}, prompt="Do it."))) == ""


def test_the_event_table_routes_shell_and_both_server_names_to_the_guard(tmp_path):
    for tool in ("Bash", "PowerShell", "mcp__project-rag__project_file", "mcp__project_rag__project_file"):
        assert "hooks.guard_engine_corpus_only" in ed.ops_for("PreToolUse", tool)
    assert "hooks.guard_engine_corpus_only" not in ed.ops_for("PreToolUse", "Read")
    out = ed.dispatch_event(_payload(tmp_path, *REPO_CALL))
    assert _decision(out) == "deny"


_WITHHELD_SPLIT_CALLS = [
    ("mcp__this-repo__read", {"path": "a.cpp"}),
    ("mcp__this_repo__search", {"query": "q"}),
    ("mcp__this-repo__search", {"query": "q", "source": "unreal"}),
    ("mcp__this-repo__status", {"help": "tools"}),
    ("mcp__index-builder__build", {}),
    ("mcp__index_builder__inspect", {}),
    ("mcp__reference-library__search", {"query": "q"}),
    ("mcp__reference_library__search", {"query": "q", "source": "project"}),
    ("mcp__reference-library__read", {"path": "a.h", "source": "unreal", "repo": "repos.x"}),
    ("mcp__reference-library__status", {}),
    ("mcp__reference-library__unreal_upgrade", {"source": "unreal"}),
    ("mcp__reference-library__new_tool", {"source": "unreal"}),
    ("mcp__project-rag__search", {"query": "q", "source": "unreal"}),
]
_ENGINE_SPLIT_CALLS = [
    ("mcp__reference-library__search", {"query": "q", "source": "unreal"}),
    ("mcp__reference_library__symbol", {"name": "AActor", "source": "unreal_5.8_runtime"}),
    ("mcp__reference-library__read", {"path": "a.h", "source": "engine"}),
    ("mcp__reference-library__status", {"help": "sources"}),
]


@pytest.mark.parametrize("tool,tool_input", _WITHHELD_SPLIT_CALLS)
def test_marked_worker_loses_repo_reads_on_the_split_servers(tmp_path, tool, tool_input):
    payload = _payload(tmp_path, tool, tool_input)
    assert _decision(g._handler(payload)) == _decision(ed.dispatch_event(payload)) == "deny"
    assert _decision(g._handler(_payload(tmp_path, tool, tool_input, prompt="Do the stage."))) == ""


@pytest.mark.parametrize("tool,tool_input", _ENGINE_SPLIT_CALLS)
def test_marked_worker_keeps_engine_sources_on_the_reference_library(tmp_path, tool, tool_input):
    payload = _payload(tmp_path, tool, tool_input)
    assert _decision(g._handler(payload)) == _decision(ed.dispatch_event(payload)) == ""


@pytest.mark.parametrize("tool,tool_input", [*_WITHHELD_SPLIT_CALLS, *_ENGINE_SPLIT_CALLS])
def test_a_repo_that_opts_out_denies_a_subagent_every_split_server_call(tmp_path, tool, tool_input):
    (tmp_path / ".git").mkdir()
    settings = tmp_path / "coordinator.local.md"
    payload = _payload(tmp_path, tool, tool_input, prompt="Do it.")
    main = {key: value for key, value in payload.items() if key != "agent_id"}
    for value, expected in (("off", "deny"), ("on", "")):
        settings.write_text(f"---\nworkflow_project_rag: {value}\n---\n", encoding="utf-8")
        assert _decision(ed.dispatch_event(payload)) == expected
        assert _decision(ed.dispatch_event(main)) == ""
