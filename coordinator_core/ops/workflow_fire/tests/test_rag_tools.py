"""Both engine launch routes grant the same example-retrieval-repo lookups, and no index control."""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path

import pytest

from coordinator_core.codex_runner import codex_spawn_env, workflow
from coordinator_core.ops.workflow_fire import fire, headless_agents
from coordinator_core.ops.workflow_fire.rag_tools import (
    CLAUDE_WORKER_RAG_TOOLS, CLAUDE_WORKER_SPLIT_TOOLS, RAG_DENY_RULES, repo_mcp_file_with_rag, repo_opts_out)
from coordinator_core.ops.workflow_fire.tests.test_headless_agents import _RAG_ENTRY, _seed_user_mcp_servers

_PREFIX = "mcp__project-rag__"


def _fired_grant() -> list[str]:
    argv = fire.build_fire_command("run.workflow.mjs", "plugin")
    start = argv.index("--allowedTools") + 1
    return argv[start:argv.index("--plugin-dir")]


def test_a_fired_session_and_a_headless_worker_hold_the_same_rag_tools() -> None:
    fired = [t for t in _fired_grant() if t.startswith(_PREFIX)]
    assert fired == list(CLAUDE_WORKER_RAG_TOOLS)
    assert headless_agents.CLAUDE_WORKER_RAG_TOOLS is CLAUDE_WORKER_RAG_TOOLS


def test_the_grant_holds_no_index_control_and_no_wildcard() -> None:
    names = [t.removeprefix(_PREFIX) for t in CLAUDE_WORKER_RAG_TOOLS]
    assert len(set(names)) == len(names)
    assert not [n for n in names if re.search(r"index|cancel|start|\*", n)]


def _settings(root: Path, *lines: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "coordinator.local.md").write_text("\n".join(["---", *lines, "---", ""]), encoding="utf-8")
    return root


def _headless_argv(root: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    _seed_user_mcp_servers({"project-rag": _RAG_ENTRY})
    monkeypatch.setattr(headless_agents.shutil, "which", lambda *_a, **_k: "claude")
    seen: list[list[str]] = []

    def stop(argv, *_a, **_k):
        seen.append(list(argv))
        raise headless_agents.AgentFailed("stop after argv")

    monkeypatch.setattr(headless_agents, "_run_admitted", stop)
    with pytest.raises(headless_agents.AgentFailed, match="stop after argv"):
        headless_agents.run_agent("x", {}, repo_root=root, artifact_dir=root / "agent", backend="claude")
    return seen[0]


def test_an_opted_out_repo_gets_no_rag_tool_on_either_route_and_another_repo_does(tmp_path, monkeypatch) -> None:
    out, other = _settings(tmp_path / "out", "workflow_project_rag: off"), _settings(tmp_path / "other", "a: b")
    for argv in (fire.build_fire_command("s.mjs", "plugin", add_dir=str(out)), _headless_argv(out, monkeypatch)):
        assert not set(CLAUDE_WORKER_RAG_TOOLS) & set(argv)
        start = argv.index("--disallowedTools") + 1
        assert tuple(argv[start:start + len(RAG_DENY_RULES)]) == RAG_DENY_RULES
        assert "--mcp-config" not in argv and "--strict-mcp-config" in argv
    for argv in (fire.build_fire_command("s.mjs", "plugin", add_dir=str(other)), _headless_argv(other, monkeypatch)):
        assert set(CLAUDE_WORKER_RAG_TOOLS) <= set(argv) and "--disallowedTools" not in argv


@pytest.mark.parametrize("line,out", [
    ("workflow_project_rag: off", True), ('workflow_project_rag: "off"  # clean room', True),
    ("workflow_project_rag: flase", True), ("workflow_project_rag:", True),
    ("  workflow_project_rag: off", True), ("workflow_project_rag : off", True), ("Workflow_ExampleRetrievalRepo: off", True),
    ('"workflow_project_rag": off', True), ("workflow_project_rag = off", True), ("workflow_project_rag", True), ("workflow_project_rag off", True), ("workflow_project_rag_x: off", False),
    ("workflow_project_rag: on", False), ("# workflow_project_rag: off", False), ("x_workflow_project_rag: off", False),
])
def test_the_setting_is_read_from_its_own_key_and_an_unknown_value_opts_out(tmp_path, line, out) -> None:
    assert repo_opts_out(_settings(tmp_path / "r", line)) is out


@pytest.mark.parametrize("text", [
    "\n---\nworkflow_project_rag: off\n---\n", "workflow_project_rag: off\n", "---\na: b\n---\n\nworkflow_project_rag: off\n",
])
def test_the_setting_counts_when_the_frontmatter_is_broken_or_missing(tmp_path, text) -> None:
    (tmp_path / "coordinator.local.md").write_text(text, encoding="utf-8")
    assert repo_opts_out(tmp_path) is True


def test_no_settings_file_keeps_the_grant_and_an_unreadable_one_drops_it(tmp_path) -> None:
    assert repo_opts_out(tmp_path) is False
    (tmp_path / "coordinator.local.md").mkdir()
    assert repo_opts_out(tmp_path) is True


def test_a_subfolder_follows_its_checkout_and_no_further(tmp_path) -> None:
    repo = _settings(tmp_path / "r", "workflow_project_rag: off")
    (repo / ".git").mkdir()
    (repo / "a" / "b").mkdir(parents=True)
    assert repo_opts_out(repo / "a" / "b") is True
    if os.name != "nt":
        (tmp_path / "link").symlink_to(repo / "a", target_is_directory=True)
        assert repo_opts_out(tmp_path / "link") is True
    inner = repo / "inner"
    (inner / ".git").mkdir(parents=True)
    assert repo_opts_out(inner) is False


def test_a_repo_level_mcp_config_naming_example_retrieval_repo_refuses_codex_and_agy(tmp_path, monkeypatch) -> None:
    repo = _settings(tmp_path / "r", "workflow_project_rag: off")
    (repo / ".codex").mkdir()
    config = repo / ".codex" / "config.toml"
    config.write_text("[mcp_servers.other]\nurl = 'http://127.0.0.1:1/mcp'\n", encoding="utf-8")
    assert _codex_worker_config(tmp_path, repo, monkeypatch, _CODEX_CONFIG)
    config.write_text("[mcp_servers.project-rag]\nurl = 'http://127.0.0.1:1/mcp'\n", encoding="utf-8")
    with pytest.raises(codex_spawn_env.SandboxSetupRefused, match="declares it"):
        _codex_worker_config(tmp_path, repo, monkeypatch, _CODEX_CONFIG)
    with pytest.raises(workflow.AgentFailed, match="declares it"):
        workflow.run_agent("x", {}, repo_root=repo, artifact_dir=repo / "a", backend="agy")


def test_a_linked_worktree_follows_its_main_checkout(tmp_path) -> None:
    main = _settings(tmp_path / "main", "workflow_project_rag: off")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'tree'}\n", encoding="utf-8")
    assert repo_opts_out(tree) is True


_CODEX_CONFIG = """model = "m"

[mcp_servers.project-rag]
url = "http://127.0.0.1:8767/mcp"

[mcp_servers.project-rag.env]
A = "1"

[mcp_servers.context7]
url = "https://example.invalid/mcp"
"""


def _codex_worker_config(tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, config: str) -> dict:
    real = tmp_path / "real-codex"
    real.mkdir(exist_ok=True)
    (real / "config.toml").write_text(config, encoding="utf-8")
    monkeypatch.setattr(codex_spawn_env, "check_pwsh_launchable", lambda env: None)
    env: dict[str, str] = {}
    codex_spawn_env.shape_codex_child(env, writable_root=repo, environ={"CODEX_HOME": str(real)})
    return tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text(encoding="utf-8"))


def test_a_codex_worker_s_config_loses_only_example_retrieval_repo_in_an_opted_out_repo(tmp_path, monkeypatch) -> None:
    out, other = _settings(tmp_path / "out", "workflow_project_rag: off"), _settings(tmp_path / "other", "a: b")
    assert set(_codex_worker_config(tmp_path, other, monkeypatch, _CODEX_CONFIG)["mcp_servers"]) == {
        "project-rag", "context7"}
    config = _codex_worker_config(tmp_path, out, monkeypatch, _CODEX_CONFIG)
    assert set(config["mcp_servers"]) == {"context7"} and config["model"] == "m"


def test_opting_out_clears_a_codex_home_seeded_before_it(tmp_path, monkeypatch) -> None:
    repo = _settings(tmp_path / "r", "a: b")
    _codex_worker_config(tmp_path, repo, monkeypatch, _CODEX_CONFIG)
    _settings(repo, "workflow_project_rag: off")
    assert set(_codex_worker_config(tmp_path, repo, monkeypatch, _CODEX_CONFIG)["mcp_servers"]) == {"context7"}


def test_a_codex_config_that_cannot_be_cleared_refuses_the_launch(tmp_path, monkeypatch) -> None:
    repo = _settings(tmp_path / "r", "workflow_project_rag: off")
    with pytest.raises(codex_spawn_env.SandboxSetupRefused, match="withholds example-retrieval-repo"):
        _codex_worker_config(tmp_path, repo, monkeypatch, "[mcp_servers]\nexample_retrieval_repo.url = \"http://127.0.0.1:1/mcp\"\n")


@pytest.mark.parametrize("backend", ["grok", "muse"])
def test_a_backend_that_cannot_be_held_to_it_is_refused(tmp_path, backend) -> None:
    repo = _settings(tmp_path / "r", "workflow_project_rag: off")
    with pytest.raises(workflow.AgentFailed, match="withholds example-retrieval-repo"):
        workflow.run_agent("x", {}, repo_root=repo, artifact_dir=repo / "a", backend=backend)


def test_the_headless_route_refuses_muse_too(tmp_path) -> None:
    repo = _settings(tmp_path / "r", "workflow_project_rag: off")
    with pytest.raises(headless_agents.AgentFailed, match="withholds example-retrieval-repo"):
        headless_agents.run_agent("x", {}, repo_root=repo, artifact_dir=repo / "a", backend="muse")


def _runner_launch(repo: Path, backend: str, monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], dict]:
    seen: dict = {}

    def stop(argv, *_a, env, **_k):
        seen.update(argv=list(argv), env=dict(env))
        raise workflow.AgentFailed("stop after argv")

    monkeypatch.setenv("COORDINATOR_PERMISSION_MODE", "auto")
    monkeypatch.setattr(workflow, "_run_admitted", stop)
    monkeypatch.setattr(workflow, "_resolve_family_cli", lambda family: [family])
    monkeypatch.setattr(workflow.shutil, "which", lambda name, path=None: f"/bin/{name}")
    with pytest.raises(workflow.AgentFailed, match="stop after argv"):
        workflow.run_agent("x", {}, repo_root=repo, artifact_dir=repo / "a", backend=backend, parent_session_id="sid")
    return seen["argv"], seen["env"]


def test_the_runner_s_claude_and_mistral_workers_are_cut_off_only_in_an_opted_out_repo(tmp_path, monkeypatch) -> None:
    out, other = _settings(tmp_path / "out", "workflow_project_rag: off"), _settings(tmp_path / "other", "a: b")
    argv = _runner_launch(out, "claude", monkeypatch)[0]
    assert "mcp__project-rag" in argv and "--strict-mcp-config" in argv
    assert "mcp__project-rag" not in _runner_launch(other, "claude", monkeypatch)[0]
    assert _runner_launch(out, "mistral", monkeypatch)[1]["VIBE_ENABLE_MCP"] == "false"
    assert _runner_launch(other, "mistral", monkeypatch)[1].get("VIBE_ENABLE_MCP") != "false"


@pytest.mark.parametrize("status", ["skipped", "shaped"])
def test_an_agy_worker_in_an_opted_out_repo_gets_no_mcp_config_or_is_refused(tmp_path, monkeypatch, status) -> None:
    repo = _settings(tmp_path / "r", "workflow_project_rag: off")
    (repo / ".project-rag").mkdir()
    asked: list = []

    def shape(env, *, repo_root, profile, omit_mcp):
        asked.append(omit_mcp)
        return workflow.AgyHomeContext(status=status, scratch_home=None, real_home=None, reason="real ~/.gemini absent",
                                       omitted_mcp=False)

    monkeypatch.setattr(workflow, "shape_agy_child", shape)
    monkeypatch.setattr(workflow, "resolve_agy", lambda *_a, **_k: ["agy"])
    monkeypatch.setattr(workflow, "_run_admitted", lambda *a, **kw: pytest.fail("provider reached"))
    with pytest.raises(workflow.AgentFailed, match="agy kept its MCP config"):
        workflow.run_agent("x", {}, repo_root=repo, artifact_dir=repo / "a", backend="agy", parent_session_id="sid")
    assert asked == [True]


_SPLIT = ("this-repo", "reference-library", "index-builder")


def _granted_servers(argv: list[str]) -> set[str]:
    start = argv.index("--allowedTools") + 1
    end = next((i for i in range(start, len(argv)) if argv[i].startswith("--")), len(argv))
    return {tool.split("__")[1] for tool in argv[start:end] if tool.startswith("mcp__")}


def test_no_route_grants_the_build_server_or_a_wildcard(tmp_path, monkeypatch) -> None:
    assert {t.split("__")[1] for t in CLAUDE_WORKER_SPLIT_TOOLS} == {"this-repo", "reference-library"}
    assert not [t for t in CLAUDE_WORKER_SPLIT_TOOLS if "*" in t or t.endswith("__check")]
    assert _granted_servers(fire.build_fire_command("s.mjs", "plugin")) == {
        "project-rag", "this-repo", "reference-library"}


def test_opting_out_denies_every_split_server_on_both_claude_routes(tmp_path, monkeypatch) -> None:
    out = _settings(tmp_path / "out", "workflow_project_rag: off")
    for argv in (fire.build_fire_command("s.mjs", "plugin", add_dir=str(out)), _headless_argv(out, monkeypatch),
                 _runner_launch(out, "claude", monkeypatch)[0]):
        for name in _SPLIT:
            assert f"mcp__{name}" in argv and f"mcp__{name.replace('-', '_')}" in argv
        assert not set(CLAUDE_WORKER_SPLIT_TOOLS) & set(argv)


def test_opting_out_clears_the_split_servers_from_a_codex_worker_s_config(tmp_path, monkeypatch) -> None:
    config = _CODEX_CONFIG + "".join(
        f'\n[mcp_servers.{name}]\nurl = "http://127.0.0.1:1/mcp"\n\n[mcp_servers.{name}.env]\nA = "1"\n'
        for name in ("this-repo", '"reference-library"', "index_builder"))
    out, other = _settings(tmp_path / "out", "workflow_project_rag: off"), _settings(tmp_path / "other", "a: b")
    assert len(_codex_worker_config(tmp_path, other, monkeypatch, config)["mcp_servers"]) == 5
    assert set(_codex_worker_config(tmp_path, out, monkeypatch, config)["mcp_servers"]) == {"context7"}
    for name in _SPLIT:
        with pytest.raises(codex_spawn_env.SandboxSetupRefused, match="withholds example-retrieval-repo"):
            _codex_worker_config(tmp_path, out, monkeypatch, f'[mcp_servers]\n{name}.url = "http://127.0.0.1:1/mcp"\n')


@pytest.mark.parametrize("name", [*_SPLIT, "this_repo", "project-rag", "project_rag"])
def test_a_repo_level_mcp_config_naming_any_code_index_server_is_found(tmp_path, name) -> None:
    config = tmp_path / ".agents" / "mcp_config.json"
    config.parent.mkdir()
    config.write_text('{"mcpServers": {"other": {}}}', encoding="utf-8")
    assert repo_mcp_file_with_rag(tmp_path) is None
    config.write_text(f'{{"mcpServers": {{"{name}": {{}}}}}}', encoding="utf-8")
    assert repo_mcp_file_with_rag(tmp_path) == config
