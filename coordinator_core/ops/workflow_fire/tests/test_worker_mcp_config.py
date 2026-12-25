"""worker_mcp_config.servers_for: the grant names the servers, the user's or a plugin's entry launches them."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core._settings_home import claude_config_dir, home_dir
from coordinator_core.ops.workflow_fire import worker_mcp_config as cfg

RAG = ("mcp__project-rag__project_symbol", "mcp__project-rag__project_file")
ENTRY = {"type": "stdio", "command": "/opt/rag/project-rag-mcp", "args": []}
STAMPED = {**ENTRY, "timeout": 30000}


def _user(servers: dict) -> None:
    (home_dir() / ".claude.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def _plugin(tmp_path: Path, manifest: dict) -> Path:
    root = tmp_path / "plugin-cache"
    root.mkdir()
    (root / ".mcp.json").write_text(json.dumps(manifest), encoding="utf-8")
    plugins = claude_config_dir() / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    (plugins / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {"p@m": [{"scope": "user", "installPath": str(root)}]}}), encoding="utf-8")
    return root


def test_server_names_are_the_distinct_prefixes_in_grant_order():
    grant = ("mcp__b__x", "mcp__a-b__y", "mcp__b__z", "Read", "Bash(git status)")
    assert cfg.server_names(grant) == ["b", "a-b"]
    assert cfg.server_names(("Read",)) == []


def test_user_entry_is_written_alone_and_other_servers_are_left_out(tmp_path):
    _user({"project-rag": ENTRY, "gemini-notebook-mcp": {"command": "nlm"}})
    path = cfg.servers_for(RAG, tmp_path)
    assert path == tmp_path / "mcp.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": {"project-rag": STAMPED}}


def test_plugin_manifest_entry_serves_when_the_user_has_none(tmp_path):
    root = _plugin(tmp_path, {"mcpServers": {"project-rag": {"command": "${CLAUDE_PLUGIN_ROOT}/bin/rag"}}})
    out = tmp_path / "out"
    out.mkdir()
    written = json.loads(cfg.servers_for(RAG, out).read_text(encoding="utf-8"))
    assert written == {"mcpServers": {"project-rag": {"command": f"{root}/bin/rag", "timeout": 30000}}}


def test_the_users_entry_outranks_a_plugin_manifest(tmp_path):
    _plugin(tmp_path, {"mcpServers": {"project-rag": {"command": "plugin"}}})
    _user({"project-rag": ENTRY})
    out = tmp_path / "out"
    out.mkdir()
    assert json.loads(cfg.servers_for(RAG, out).read_text(encoding="utf-8"))["mcpServers"] == {"project-rag": STAMPED}


def test_a_granted_server_with_no_entry_is_a_typed_refusal_naming_it(tmp_path):
    _user({"other": ENTRY})
    _plugin(tmp_path, {"mcpServers": {}})
    with pytest.raises(cfg.WorkerMcpConfigRefused, match="project-rag"):
        cfg.servers_for(RAG, tmp_path)
    assert not (tmp_path / "mcp.json").exists()


def test_no_config_files_at_all_is_a_refusal_not_an_empty_config(tmp_path):
    with pytest.raises(cfg.WorkerMcpConfigRefused, match="project-rag"):
        cfg.servers_for(RAG, tmp_path)


def test_a_grant_naming_no_server_is_refused(tmp_path):
    with pytest.raises(cfg.WorkerMcpConfigRefused, match="no MCP server"):
        cfg.servers_for(("Read", "Bash(git status)"), tmp_path)


def _written(tmp_path: Path, grant=RAG) -> dict:
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    return json.loads(cfg.servers_for(grant, out).read_text(encoding="utf-8"))["mcpServers"]


def test_user_sourced_example_retrieval_repo_entry_is_stamped_without_aliasing_the_source(tmp_path):
    _user({"project-rag": ENTRY})
    assert _written(tmp_path)["project-rag"] == {**ENTRY, "timeout": 30000}
    assert "timeout" not in ENTRY


def test_plugin_sourced_example_retrieval_repo_entry_is_stamped(tmp_path):
    _plugin(tmp_path, {"mcpServers": {"project-rag": {"command": "plugin"}}})
    assert _written(tmp_path)["project-rag"] == {"command": "plugin", "timeout": 30000}


@pytest.mark.parametrize("kept", [1000, 15000, 30000])
def test_an_in_range_timeout_is_kept(tmp_path, kept):
    _user({"project-rag": {**ENTRY, "timeout": kept}})
    assert _written(tmp_path)["project-rag"]["timeout"] == kept


@pytest.mark.parametrize("bad", [999, 30001, 1_000_000, "30000", 15000.5, True, None])
def test_an_out_of_range_or_non_int_timeout_is_replaced(tmp_path, bad):
    _user({"project-rag": {**ENTRY, "timeout": bad}})
    assert _written(tmp_path)["project-rag"]["timeout"] == 30000


def test_fenced_entry_stamps_a_copy_of_example_retrieval_repo_and_leaves_others_alone():
    source = dict(ENTRY)
    assert cfg.fenced_entry("project-rag", source) == STAMPED
    assert "timeout" not in source
    assert cfg.fenced_entry("project-rag", {**ENTRY, "timeout": 5000})["timeout"] == 5000
    other = {"command": "x"}
    assert cfg.fenced_entry("other", other) is other


def test_other_servers_are_not_stamped(tmp_path):
    _user({"project-rag": ENTRY, "other": {"command": "x"}})
    written = _written(tmp_path, RAG + ("mcp__other__t",))
    assert written["other"] == {"command": "x"}
    assert written["project-rag"]["timeout"] == 30000


def test_claude_config_dir_override_locates_the_user_config(tmp_path, monkeypatch):
    elsewhere = tmp_path / "cfg"
    elsewhere.mkdir()
    (elsewhere / ".claude.json").write_text(json.dumps({"mcpServers": {"project-rag": ENTRY}}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(elsewhere))
    out = tmp_path / "out"
    out.mkdir()
    assert json.loads(cfg.servers_for(RAG, out).read_text(encoding="utf-8"))["mcpServers"] == {"project-rag": STAMPED}


SPLIT = ("mcp__this-repo__read", "mcp__reference-library__search")


@pytest.mark.parametrize("names,kept", [
    (("project-rag",), RAG),
    (("project-rag", "this-repo", "reference-library"), RAG + SPLIT),
    (("this-repo", "reference-library", "index-builder"), SPLIT),
    (("this-repo",), SPLIT[:1]),
    ((), RAG),
])
def test_served_tools_follow_the_servers_the_box_has(names, kept):
    _user({name: ENTRY for name in names})
    assert cfg.served_tools(("Read", *RAG, *SPLIT, "mcp__other__t")) == ("Read", *kept, "mcp__other__t")


def test_a_split_server_entry_carries_the_call_timeout(tmp_path):
    _user({"this-repo": ENTRY, "reference-library": ENTRY})
    assert _written(tmp_path, SPLIT) == {"this-repo": STAMPED, "reference-library": STAMPED}
