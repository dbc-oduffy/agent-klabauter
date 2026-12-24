"""research.close judges agents by the gated-roles file under the live coordinator root, at default arguments."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.install import plugin_cache_sessions
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import rag_use
from coordinator_core.ops.research_close import _handler

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RUN = "pipeline-research-20261130T175806-a0bf52"
SESSION = "sess-live-root"
RAG = "mcp__project-rag__project_symbol"
LIVE_ONLY_ROLE = "coordinator:live-only-role"
REGISTERED_ONLY_ROLE = "coordinator:registered-only-role"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, creationflags=_NOWIN,
    ).stdout.strip()


def _tool_use(msg_id: str, name: str) -> str:
    return json.dumps({"requestId": f"r-{msg_id}", "message": {
        "id": msg_id, "model": "claude-sonnet-5-5", "role": "assistant",
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "content": [{"type": "tool_use", "id": f"t-{msg_id}", "name": name, "input": {}}]}})


def _roles_file(root: Path, gated: list[str]) -> None:
    path = root / "contract" / "project-rag-gated-roles.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"gated_roles": gated, "exempt": ["*executor*"]}), encoding="utf-8")


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    """`env.add(agent_type, calls)` adds a worker; `env.close()` runs research.close with no plugin_root."""
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("CLAUDE_HOME", str(cfg))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv("COORDINATOR_PLUGIN_ROOTS", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(rag_use, "rag_installed", lambda _root: True)
    monkeypatch.setattr(rag_use, "rag_tier", lambda _root, **_kw: rag_use.TIER_RAG)
    monkeypatch.setattr("coordinator_core.bash_guards._rag_serving.serves_repo", lambda _cwd=None: True)

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\n")
    (repo / "seed.txt").write_text("seed\n")
    _git(repo, "add", "seed.txt")
    _git(repo, "commit", "-q", "-m", "seed")
    scratch = tmp_path / "scratch-run"
    scratch.mkdir()
    (scratch / "out.md").write_text("output\n")

    (cfg / "plugins").mkdir(parents=True)
    (cfg / "plugins" / "installed_plugins.json").write_text(json.dumps({"plugins": {}}), encoding="utf-8")
    wf = cfg / "projects" / "slug" / SESSION / "subagents" / "workflows" / "wf_one"
    wf.mkdir(parents=True)
    agents: list[tuple[str, str]] = []

    class Env:
        pass

    e = Env()

    def add(agent_type: str, calls: int) -> None:
        agent_id = f"a{len(agents) + 1}"
        agents.append((agent_id, f"worker:{len(agents) + 1}"))
        (wf / "journal.jsonl").write_text(
            "\n".join(json.dumps({"type": "started", "agentId": a, "label": lab}) for a, lab in agents) + "\n",
            encoding="utf-8")
        head = json.dumps({"type": "user", "message": {"role": "user", "content": f"run {RUN}: write {scratch}/out.md"}})
        lines = [head] + [_tool_use(f"{agent_id}-{i}", n) for i, n in enumerate([RAG] * calls + ["Read"])]
        (wf / f"agent-{agent_id}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (wf / f"agent-{agent_id}.meta.json").write_text(json.dumps({"agentType": agent_type}), encoding="utf-8")

    def live_root(gated: list[str] | None) -> Path:
        root = tmp_path / "pluginsdir" / "coordinator"
        root.mkdir(parents=True)
        if gated is not None:
            _roles_file(root, gated)
        plugin_cache_sessions.write_binding(SESSION, str(root), claude_home=cfg)
        return root

    def registered_root(gated: list[str]) -> Path:
        root = tmp_path / "registered" / "other-plugin"
        root.mkdir(parents=True)
        _roles_file(root, gated)
        (cfg / "plugins" / "installed_plugins.json").write_text(json.dumps(
            {"plugins": {"other@mkt": [{"installPath": str(root)}]}}), encoding="utf-8")
        return root

    def close() -> dict:
        params = {"scratch_dir": str(scratch), "tier": "corpus", "run_id": RUN, "topic_slug": "topic",
                  "session_id": SESSION}
        return asyncio.run(_handler(params, repo / ".git"))

    e.add, e.close, e.live_root, e.registered_root, e.repo = add, close, live_root, registered_root, repo
    return e


def _flagged(out: dict) -> list[str]:
    return [w["agent_type"] for w in out["rag_use"]["per_worker"] if w["gated"] and w["verdict"] == "fail"]


def test_live_root_roles_file_flags_a_silent_gated_agent(env):
    env.live_root([LIVE_ONLY_ROLE.split(":")[1]])
    env.add(LIVE_ONLY_ROLE, 0)
    out = env.close()
    assert out["rag_use"]["roles_source"] == "file", out["rag_use"]
    assert out["committed"] is True and "halted" not in out, out
    assert out["rag_use"]["verdict"] == rag_use.RAG_NOT_USED
    assert _flagged(out) == [LIVE_ONLY_ROLE]


def test_live_root_wins_over_a_registered_copy(env):
    env.registered_root([REGISTERED_ONLY_ROLE.split(":")[1]])
    env.live_root([LIVE_ONLY_ROLE.split(":")[1]])
    env.add(LIVE_ONLY_ROLE, 0)
    out = env.close()
    assert out["rag_use"]["roles_source"] == "file"
    assert out["committed"] is True, out
    assert _flagged(out) == [LIVE_ONLY_ROLE]


def test_a_live_root_without_the_file_leaves_the_registered_copy_in_force(env):
    env.registered_root([REGISTERED_ONLY_ROLE.split(":")[1]])
    env.live_root(None)
    env.add(REGISTERED_ONLY_ROLE, 0)
    out = env.close()
    assert out["rag_use"]["roles_source"] == "file"
    assert _flagged(out) == [REGISTERED_ONLY_ROLE]


def test_no_root_carrying_the_file_keeps_the_fallback(env):
    env.live_root(None)
    env.add(LIVE_ONLY_ROLE, 0)
    out = env.close()
    assert out["rag_use"]["roles_source"] == "fallback"
    assert out["rag_use"]["roles_reason"] == "gated-roles file not found"
    assert out["committed"] is True, out
