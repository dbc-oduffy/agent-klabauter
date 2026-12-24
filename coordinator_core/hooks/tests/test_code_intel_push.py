"""code_intel_push: the SubagentStart code-search duty, compared with the installed plugin's text."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

from coordinator_core.hooks.support.code_intel_push import code_intel_push

_PLUGIN_MODULES = ("_example_retrieval_repo_guard", "_example_retrieval_repo_nudge", "_ue_repo_kind")


def _installed_plugin() -> Path | None:
    try:
        from coordinator_core.ops.dispatch_emit.plugin_review_overlay import (
            _plugin_name,
            installed_plugin_roots,
        )

        for root in map(Path, installed_plugin_roots()):
            if _plugin_name(root) == "coordinator" and (root / "hooks" / "scripts" / "_example_retrieval_repo_guard.py").is_file():
                return root
    except Exception:
        return None
    return None


_INSTALLED = _installed_plugin()


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    fake = tmp_path / "home"
    fake.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake))
    return fake


@pytest.fixture
def plugin(tmp_path):
    root = tmp_path / "plugin"
    (root / "agents").mkdir(parents=True)
    (root / "contract").mkdir()
    (root / "contract" / "project-rag-gated-roles.json").write_text(
        json.dumps({"providers": [{
            "tier": "ue",
            "detect": ["ue-addon"],
            "ue_cadence": {"window_tool_calls": 7, "min_rag_calls": 3},
            "duty_text": "UE {min_rag_calls} IN {window_tool_calls}.",
        }]}),
        encoding="utf-8",
    )
    return root


def _repo(tmp_path: Path, *, rag: bool = True) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    if rag:
        (repo / ".project-rag").mkdir()
    return repo


def _push(repo, plugin, agent_type="coordinator:code-reviewer", effective=None):
    return code_intel_push(str(repo), agent_type, effective or agent_type, str(plugin))


def test_code_agent_on_a_rag_repo_gets_lead_and_duty(tmp_path, plugin):
    text = _push(_repo(tmp_path), plugin)
    assert text.startswith("CODE INTELLIGENCE FIRST: YOU MUST CALL EXAMPLE-RETRIEVAL-REPO")
    assert text.endswith("REPORT IT AS A GAP AND CONTINUE.")


def test_non_code_agent_gets_nothing_with_or_without_rag(tmp_path, plugin, home):
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"serena": {}}}), encoding="utf-8")
    assert _push(_repo(tmp_path / "a"), plugin, "coordinator:executor") == ""
    assert _push(_repo(tmp_path / "b", rag=False), plugin, "coordinator:executor") == ""


def test_code_agent_without_rag_or_other_tool_gets_nothing(tmp_path, plugin):
    assert _push(_repo(tmp_path, rag=False), plugin) == ""


def test_code_agent_without_rag_is_pointed_at_the_configured_tool(tmp_path, plugin, home):
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"Serena": {}}}), encoding="utf-8")
    text = _push(_repo(tmp_path, rag=False), plugin)
    assert "THESE TOOLS" in text and ": Serena. " in text


def test_unreal_repo_takes_the_contract_duty_from_a_subdirectory(tmp_path, plugin):
    repo = _repo(tmp_path)
    (repo / "Game.uproject").write_text("{}", encoding="utf-8")
    (repo / "Source").mkdir()
    assert _push(repo / "Source", plugin).endswith("UE 3 IN 7.")


def test_named_agent_is_judged_by_its_name(tmp_path, plugin):
    repo = _repo(tmp_path)
    assert _push(repo, plugin, "worker-1", "coordinator:code-reviewer") == ""
    assert _push(repo, plugin, "diff-reviewer", "coordinator:code-reviewer") != ""


@pytest.mark.parametrize(
    "tools, reaches",
    [("Read, Grep", False), ('["Read"]', False), ("Read, ToolSearch", True), ("mcp__project-rag__project_symbol", True)],
)
def test_agent_file_tools_list_decides_by_effective_type(tmp_path, plugin, tools, reaches):
    (plugin / "agents" / "code-reviewer.md").write_text(
        f"---\nname: code-reviewer\ntools: {tools}\n---\nbody\n", encoding="utf-8"
    )
    assert bool(_push(_repo(tmp_path), plugin)) is reaches


@pytest.mark.parametrize("plugin_root", [None, ""])
def test_missing_plugin_root_gives_nothing(tmp_path, plugin_root):
    repo = _repo(tmp_path)
    assert code_intel_push(str(repo), "coordinator:code-reviewer", "coordinator:code-reviewer", plugin_root) == ""


def test_never_raises(plugin):
    assert code_intel_push(None, None, None, str(plugin)) == ""


@pytest.fixture
def plugin_guard(monkeypatch):
    if _INSTALLED is None:
        pytest.skip("no coordinator plugin installed")
    monkeypatch.syspath_prepend(str(_INSTALLED / "hooks" / "scripts"))
    for name in _PLUGIN_MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)
    yield importlib.import_module("_example_retrieval_repo_guard")
    for name in _PLUGIN_MODULES:
        sys.modules.pop(name, None)


@pytest.mark.parametrize("agent_type", ["coordinator:code-reviewer", "coordinator:executor"])
@pytest.mark.parametrize("kind", ["rag", "ue", "tools", "bare"])
def test_text_equals_the_installed_plugins(tmp_path, home, plugin_guard, kind, agent_type):
    repo = _repo(tmp_path, rag=kind in ("rag", "ue"))
    if kind == "ue":
        (repo / "coordinator.local.md").write_text("---\nproject_type: unreal-engine\n---\n", encoding="utf-8")
    if kind == "tools":
        (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"serena": {}, "scip-x": {}}}), encoding="utf-8")
    expected = plugin_guard.push_text(str(repo), agent_type, include_nudge=False)
    assert code_intel_push(str(repo), agent_type, agent_type, str(_INSTALLED)) == expected
