"""SubagentStart catering adds the cite-every-UE-fact clause to any worker but op-relay on a UE repo with example-game-repo."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.hooks.cater_subagent_start import compose_catering
from coordinator_core.ops.dispatch_emit import rag_use
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
from coordinator_core.ops.dispatch_emit.ue_engine_facts import CITATION_MARK


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude-config"))
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "no-plugin"))
    from coordinator_core.bash_guards import _rag_serving

    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: False)


def _repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, ue: bool = True, example_game_repo: bool = True) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    if ue:
        (repo / "Game.uproject").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(rag_use, "example_game_repo_installed", lambda *a, **k: example_game_repo)
    return repo


def _payload(agent_type: str, repo: Path) -> dict:
    return {"agent_type": agent_type, "agent_id": "a1", "session_id": "s1", "cwd": str(repo)}


def _delivered(out: str, repo: Path) -> str:
    """The injection plus the companion file its `blocks_path:` pointer names; the clause rides in the file."""
    prefix = "blocks_path: "
    line = next((ln for ln in out.splitlines() if prefix in ln), None)
    if line is None:
        return out
    rel = line[line.index(prefix) + len(prefix):].strip()
    return out + "\n" + (repo / rel).read_text(encoding="utf-8")


@pytest.mark.parametrize("agent", ["coordinator:executor", "general-purpose", "my-plugin:tuner"])
def test_any_worker_on_a_ue_example_game_repo_repo_gets_the_clause_once(tmp_path, monkeypatch, agent):
    repo = _repo(tmp_path, monkeypatch)
    out = compose_catering(_payload(agent, repo), cwd=str(repo))
    assert CITATION_MARK not in out
    assert _delivered(out, repo).count(CITATION_MARK) == 1


def test_worker_clause_carries_the_use_example_game_repo_first_line(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ue_engine_facts import EXAMPLE_GAME_REPO_FIRST_LINE

    repo = _repo(tmp_path, monkeypatch)
    out = compose_catering(_payload("coordinator:executor", repo), cwd=str(repo))
    assert EXAMPLE_GAME_REPO_FIRST_LINE not in out
    assert _delivered(out, repo).count(EXAMPLE_GAME_REPO_FIRST_LINE) == 1


@pytest.mark.parametrize("ue,example-game-repo", [(False, True), (True, False)])
def test_no_first_line_without_ue_or_example_game_repo(tmp_path, monkeypatch, ue, example_game_repo):
    from coordinator_core.ops.dispatch_emit.ue_engine_facts import EXAMPLE_GAME_REPO_FIRST_LINE

    repo = _repo(tmp_path, monkeypatch, ue=ue, example_game_repo=example_game_repo)
    assert EXAMPLE_GAME_REPO_FIRST_LINE not in _delivered(compose_catering(_payload("coordinator:executor", repo), cwd=str(repo)), repo)


def test_op_relay_gets_no_clause(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)
    assert CITATION_MARK not in _delivered(compose_catering(_payload("coordinator:op-relay", repo), cwd=str(repo)), repo)


@pytest.mark.parametrize("ue,example-game-repo", [(False, True), (True, False)])
def test_non_ue_or_no_example_game_repo_adds_nothing(tmp_path, monkeypatch, ue, example_game_repo):
    repo = _repo(tmp_path, monkeypatch, ue=ue, example_game_repo=example_game_repo)
    assert CITATION_MARK not in _delivered(compose_catering(_payload("coordinator:executor", repo), cwd=str(repo)), repo)


def test_a_spawn_prompt_already_carrying_the_mark_gets_no_second_clause(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)
    monkeypatch.setattr(chan, "read_spawn_prompt", lambda _p: f"task\n{CITATION_MARK} as you go")
    assert CITATION_MARK not in _delivered(compose_catering(_payload("coordinator:executor", repo), cwd=str(repo)), repo)


def test_a_raising_detector_yields_no_clause(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)

    def _boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(rag_use, "example_game_repo_installed", _boom)
    assert CITATION_MARK not in _delivered(compose_catering(_payload("coordinator:executor", repo), cwd=str(repo)), repo)
