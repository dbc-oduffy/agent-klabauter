"""The SubagentStart example-retrieval-repo leg delivers the repo-key sentence once, even when the rag-first line is already carried."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.bash_guards import _rag_serving
from coordinator_core.hooks import cater_subagent_start as mod
from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan

_KEY = "repos.claude_unreal_holodeck"
_KEY_MARK = "example-retrieval-repo repo key for this run:"
_SENTENCE = f'{_KEY_MARK} pass repo="{_KEY}" (never the directory name).'
_LINE_MARK = "Code lookup: example-retrieval-repo first."


@pytest.fixture(autouse=True)
def _served(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: True)
    monkeypatch.setattr(_rag_serving, "rag_repo_key", lambda cwd=None: _KEY)
    monkeypatch.setattr("coordinator_core._settings_home.settings_home", lambda: tmp_path / "home")


def _payload(session: str = "s-key") -> dict:
    return {"session_id": session, "agent_id": "a1"}


def _leg(tmp_path: Path, prompt: str = "", already: str = "", session: str = "s-key") -> str:
    return mod._compose_example_retrieval_repo_leg(_payload(session), str(tmp_path), already)


def test_spawn_prompt_without_the_line_gets_the_line_with_the_key(tmp_path, monkeypatch):
    monkeypatch.setattr(chan, "read_spawn_prompt", lambda _p: "task")
    out = _leg(tmp_path)
    assert out.count(_LINE_MARK) == 1 and out.count(_SENTENCE) == 1


def test_plugin_token_prompt_still_receives_the_key_sentence_exactly_once(tmp_path, monkeypatch):
    monkeypatch.setattr(chan, "read_spawn_prompt", lambda _p: "task\nEXAMPLE-RETRIEVAL-REPO-FIRST: example-retrieval-repo is running here")
    first = _leg(tmp_path)
    assert first.strip() == _SENTENCE
    assert _LINE_MARK not in first
    assert _leg(tmp_path) == ""


def test_prompt_already_carrying_the_key_gets_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(chan, "read_spawn_prompt", lambda _p: f"task\nEXAMPLE-RETRIEVAL-REPO-FIRST: x\n{_SENTENCE}")
    assert _leg(tmp_path) == ""


def test_already_composed_line_without_key_gets_the_sentence_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(chan, "read_spawn_prompt", lambda _p: "task")
    out = _leg(tmp_path, already=f"{_LINE_MARK} x")
    assert out.strip() == _SENTENCE


def test_already_composed_line_with_key_gets_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(chan, "read_spawn_prompt", lambda _p: "task")
    assert _leg(tmp_path, already=f"{_LINE_MARK} x {_SENTENCE}") == ""


def test_unregistered_repo_with_plugin_token_gets_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(_rag_serving, "rag_repo_key", lambda cwd=None: None)
    monkeypatch.setattr(chan, "read_spawn_prompt", lambda _p: "EXAMPLE-RETRIEVAL-REPO-FIRST: x")
    assert _leg(tmp_path) == ""
