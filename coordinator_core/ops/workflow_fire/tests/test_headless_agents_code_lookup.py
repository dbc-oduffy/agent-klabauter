"""The claude argv `run_agent` builds for a marked and an unmarked worker prompt."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import code_lookup
from coordinator_core.ops.workflow_fire import headless_agents
from coordinator_core.ops.workflow_fire.tests.test_headless_agents import _RAG_ENTRY, _seed_user_mcp_servers

MARKED = "Read the code.\n" + code_lookup.brief_line(code_lookup.CodeLookup("engine_corpus_only", "b" * 40, "param"))


def _argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt: str, options: dict | None = None) -> list[str]:
    _seed_user_mcp_servers({"project-rag": _RAG_ENTRY})
    monkeypatch.setattr(headless_agents.shutil, "which", lambda *_a, **_k: "claude")
    seen: list[list[str]] = []

    def stop(argv, *_a, **_k):
        seen.append(list(argv))
        raise headless_agents.AgentFailed("stop after argv")

    monkeypatch.setattr(headless_agents, "_run_admitted", stop)
    with pytest.raises(headless_agents.AgentFailed, match="stop after argv"):
        headless_agents.run_agent(prompt, options or {}, repo_root=tmp_path,
                                  artifact_dir=tmp_path / "agent", backend="claude")
    return seen[0]


def _values(argv: list[str], flag: str) -> list[str]:
    """The arguments after `flag`, up to the next `--` flag."""
    values: list[str] = []
    for arg in argv[argv.index(flag) + 1:]:
        if arg.startswith("--"):
            break
        values.append(arg)
    return values


def _qualified(names: tuple[str, ...]) -> list[str]:
    return [f"mcp__project-rag__{name}" for name in names]


def test_marked_prompt_grants_engine_tools_and_denies_repo_reaching_ones(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = _argv(tmp_path, monkeypatch, MARKED)
    assert _values(argv, "--allowedTools") == _qualified(code_lookup.ENGINE_ONLY_TOOLS)
    assert _values(argv, "--disallowedTools") == [
        *_qualified(code_lookup.REPO_REACHING_TOOLS), *code_lookup.SHELL_DENY_RULES]
    assert "--strict-mcp-config" in argv and "--mcp-config" in argv


def test_unmarked_prompt_keeps_the_full_grant_and_denies_nothing(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = _argv(tmp_path, monkeypatch, "Read the code.")
    assert _values(argv, "--allowedTools") == list(headless_agents.CLAUDE_WORKER_RAG_TOOLS)
    assert "--disallowedTools" not in argv
    assert argv[argv.index("--allowedTools") + 1 + len(headless_agents.CLAUDE_WORKER_RAG_TOOLS)] \
        == "--strict-mcp-config"


def test_every_default_rag_tool_is_granted_or_denied_for_a_marked_prompt() -> None:
    default = {t.removeprefix("mcp__project-rag__") for t in headless_agents.CLAUDE_WORKER_RAG_TOOLS}
    assert default <= set(code_lookup.ENGINE_ONLY_TOOLS) | set(code_lookup.REPO_REACHING_TOOLS)
    assert not set(code_lookup.ENGINE_ONLY_TOOLS) & set(code_lookup.REPO_REACHING_TOOLS)


def test_marked_prompt_with_no_mcp_servers_still_loads_no_server(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = _argv(tmp_path, monkeypatch, MARKED, {"mcpServers": []})
    assert not any("mcp__project-rag" in arg for arg in argv)
    assert set(code_lookup.SHELL_DENY_RULES) <= set(_values(argv, "--disallowedTools"))
    assert "Bash(python -m project_rag*)" in code_lookup.SHELL_DENY_RULES
    assert not any("git" in rule for rule in code_lookup.SHELL_DENY_RULES)
    assert "--strict-mcp-config" in argv
