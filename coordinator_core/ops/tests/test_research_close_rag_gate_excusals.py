"""research.close commits a run whose only rag-silent agents are non-claim roles, halted-segment agents, superseded scouts, or a web-only run's workers."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import rag_use
from coordinator_core.testing import git_setup
from coordinator_core.ops.research_close import _handler

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RUN = "pipeline-research-20261129T173946-43c8ec"
SESSION = "sess-close-excuse"
RAG = "mcp__project-rag__project_symbol"
SEGMENTS = ["seg-live", "seg-halt"]
SPECIALIST = "coordinator:research-specialist"
SCOUT = "coordinator:research-scout"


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


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / ".git" / "info" / "exclude").write_text(".coordinator-local/\n")
    (r / "seed.txt").write_text("seed\n")
    _git(r, "add", "seed.txt")
    _git(r, "commit", "-q", "-m", "seed")
    return r


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    s = tmp_path / "scratch-run"
    (s / "seg-live").mkdir(parents=True)
    (s / "seg-live" / "out.md").write_text("live output\n")
    return s


@pytest.fixture
def env(tmp_path: Path, repo: Path, scratch: Path, monkeypatch):
    """`env.add(label, agent_type, calls, segment)` adds a worker; `env.close(**params)` runs research.close; `env.roots` are the installed plugin roots."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(rag_use, "rag_installed", lambda _root: True)
    monkeypatch.setattr(rag_use, "rag_tier", lambda _root, **_kw: rag_use.TIER_RAG)
    monkeypatch.setattr("coordinator_core.bash_guards._rag_serving.serves_repo", lambda _cwd=None: True)
    roots: list[Path] = []
    monkeypatch.setattr(rag_use, "live_plugin_roots", lambda _sid=None: [])
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.plugin_review_overlay.installed_plugin_roots",
        lambda *_a, **_k: list(roots))
    wf = tmp_path / "cfg" / "projects" / "slug" / SESSION / "subagents" / "workflows" / "wf_one"
    wf.mkdir(parents=True)
    agents: list[tuple[str, str]] = []

    class Env:
        pass

    env = Env()

    def add(label: str, agent_type: str, calls: int, segment: str | None = "seg-live") -> None:
        agent_id = f"a{len(agents) + 1}"
        agents.append((agent_id, label))
        (wf / "journal.jsonl").write_text(
            "\n".join(json.dumps({"type": "started", "agentId": a, "label": lab}) for a, lab in agents) + "\n",
            encoding="utf-8")
        where = f"{scratch}/{segment}/out.md" if segment else f"{scratch}/root.md"
        head = json.dumps({"type": "user", "message": {"role": "user", "content": f"run {RUN}: write {where}"}})
        lines = [head] + [_tool_use(f"{agent_id}-{i}", n) for i, n in enumerate([RAG] * calls + ["Read"])]
        (wf / f"agent-{agent_id}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (wf / f"agent-{agent_id}.meta.json").write_text(json.dumps({"agentType": agent_type}), encoding="utf-8")

    def close(**extra) -> dict:
        params = {
            "scratch_dir": str(scratch), "tier": "corpus", "run_id": RUN, "topic_slug": "topic",
            "session_id": SESSION, "segment_dirs": SEGMENTS, "halted_segments": ["seg-halt"],
        }
        params.update(extra)
        return asyncio.run(_handler(params, repo / ".git"))

    env.add, env.close, env.roots, env.repo = add, close, roots, repo
    return env


def _mixed_run(env) -> None:
    env.add("specialist:1", SPECIALIST, 3)
    env.add("brief-author", "coordinator:research-brief-author", 0)
    env.add("notebooklm-research-scout", "coordinator:notebooklm-research-scout", 0, "seg-halt")
    env.add("specialist:2", SPECIALIST, 0, "seg-halt")
    env.add("scout:1", SCOUT, 0)
    env.add("rescout:1", SCOUT, 2)


def _install_roles_file(tmp_path: Path, env) -> None:
    plugin = tmp_path / "installed-plugin"
    roles = plugin / "contract" / "project-rag-gated-roles.json"
    roles.parent.mkdir(parents=True)
    roles.write_text(json.dumps({
        "gated_roles": ["research-specialist", "research-scout"],
        "exempt": ["*executor*"],
    }), encoding="utf-8")
    env.roots.append(plugin)


def _excused(out: dict) -> dict:
    return {w["label"]: w["excused_by"] for w in out["rag_use"]["per_worker"] if w.get("excused_by")}


def test_mixed_run_of_non_claim_halted_and_superseded_agents_commits_on_the_fallback(env):
    _mixed_run(env)
    before = _git(env.repo, "rev-list", "--count", "HEAD")
    out = env.close()
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert int(_git(env.repo, "rev-list", "--count", "HEAD")) == int(before) + 1
    assert out["rag_use"]["roles_source"] == "fallback"
    assert _excused(out) == {"specialist:2": "halted_segment", "scout:1": "rescout"}
    assert "halted_by" not in out["rag_use"]


def test_mixed_run_commits_with_a_roles_file_under_an_installed_root(env, tmp_path):
    _install_roles_file(tmp_path, env)
    _mixed_run(env)
    out = env.close()
    assert out["committed"] is True, out
    assert out["rag_use"]["roles_source"] == "file"
    assert _excused(out) == {"specialist:2": "halted_segment", "scout:1": "rescout"}


def _flagged(out: dict) -> list[str]:
    assert out["committed"] is True and "halted" not in out, out
    assert out["rag_use"]["verdict"] == rag_use.RAG_NOT_USED
    return [w["agent_id"] for w in out["rag_use"]["per_worker"] if w["verdict"] == "fail"]


@pytest.mark.parametrize("with_file", [False, True])
def test_a_live_silent_claim_role_is_flagged_and_names_only_that_agent(env, tmp_path, with_file):
    if with_file:
        _install_roles_file(tmp_path, env)
    _mixed_run(env)
    env.add("specialist:3", SPECIALIST, 0)
    out = env.close()
    assert out["exit_code"] == 0
    assert _flagged(out) == ["a7"]


def test_halted_segment_agent_is_not_excused_without_the_halted_segments_param(env):
    env.add("specialist:1", SPECIALIST, 3)
    env.add("specialist:2", SPECIALIST, 0, "seg-halt")
    (env.repo.parent / "scratch-run" / "seg-halt").mkdir()
    (env.repo.parent / "scratch-run" / "seg-halt" / "late.md").write_text("late output\n")
    out = env.close(halted_segments=[])
    assert _flagged(out) == ["a2"]


def test_a_scouts_tier_close_still_excuses_by_the_callers_segment_dirs(env):
    env.add("specialist:1", SPECIALIST, 3)
    env.add("specialist:2", SPECIALIST, 0, "seg-halt")
    (env.repo.parent / "scratch-run" / "digest-a.md").write_text("alpha\n")
    out = env.close(tier="scouts")
    assert out["committed"] is True, out
    assert _excused(out) == {"specialist:2": "halted_segment"}


def _ue_tier(monkeypatch) -> None:
    monkeypatch.setattr(rag_use, "rag_tier", lambda _root, **_kw: rag_use.TIER_UE)


def test_a_web_only_run_in_a_ue_repo_commits_with_silent_workers(env, scratch, monkeypatch):
    _ue_tier(monkeypatch)
    (scratch / "ask.md").write_text("Target: web\nHow is eye colour read from ordinary photos?\n")
    env.add("specialist:1", SPECIALIST, 0)
    env.add("scout:1", SCOUT, 0)
    out = env.close(halted_segments=[], segment_dirs=[])
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert "halted" not in out


@pytest.mark.parametrize("line", ["Target: repo `/some/repo`", "1. Target: unreal", "## Research\n\nrepo target: /r"])
def test_a_run_whose_ask_names_the_repo_or_corpus_is_still_gated_in_a_ue_repo(env, scratch, monkeypatch, line):
    _ue_tier(monkeypatch)
    (scratch / "ask.md").write_text(f"{line}\nHow is X read?\n")
    env.add("specialist:1", SPECIALIST, 0)
    out = env.close(halted_segments=[], segment_dirs=["seg-live"])
    assert _flagged(out) == ["a1"]


def test_an_ask_without_a_target_line_is_still_gated_in_a_ue_repo(env, scratch, monkeypatch):
    _ue_tier(monkeypatch)
    (scratch / "ask.md").write_text("How is eye colour read from ordinary photos?\n")
    env.add("specialist:1", SPECIALIST, 0)
    out = env.close(halted_segments=[], segment_dirs=["seg-live"])
    assert _flagged(out) == ["a1"]


def test_a_run_with_no_source_record_is_still_gated_in_a_ue_repo(env, monkeypatch):
    _ue_tier(monkeypatch)
    env.add("specialist:1", SPECIALIST, 0)
    out = env.close(halted_segments=[], segment_dirs=["seg-live"])
    assert _flagged(out) == ["a1"]


@pytest.mark.parametrize(("research", "gated"), [
    ("value_class: scouts\n  appetite: medium\n  sources: [web]\n", False),
    ("value_class: scouts\n  appetite: medium\n", False),
    ("value_class: corpus\n  appetite: medium\n  sources: [web, repo]\n", True),
    ("value_class: scouts\n  appetite: medium\n  sources: [web]\n  targets: [{source: repo, ref: .}]\n", True),
    ("value_class: scouts\n  appetite: medium\n  seeds: [{kind: repo, url: x}]\n", True),
])
def test_the_sizing_research_block_decides_whether_the_repo_is_a_source(env, monkeypatch, research, gated):
    _ue_tier(monkeypatch)
    rel = "state/sizings/sizing.yaml"
    (env.repo / rel).parent.mkdir(parents=True)
    (env.repo / rel).write_text(f"intent: x\nresearch:\n  {research}")
    _git(env.repo, "add", rel)
    _git(env.repo, "commit", "-q", "-m", "sizing")
    env.add("specialist:1", SPECIALIST, 0)
    out = env.close(halted_segments=[], segment_dirs=["seg-live"], sizing=rel)
    if gated:
        assert _flagged(out) == ["a1"]
    else:
        assert out["committed"] is True and "rag_use" not in out, out
