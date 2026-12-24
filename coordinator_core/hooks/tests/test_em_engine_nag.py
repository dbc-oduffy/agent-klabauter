"""hooks.em_engine_nag opens the task turn and never advises."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import em_engine_nag as nag
from coordinator_core.session import skill_engine_role

_SID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _sdir(repo: Path) -> Path:
    return repo / ".coordinator-local" / "coordinator-sessions" / _SID


def _fire(repo: Path, prompt: str = "build a nightly pipeline", **extra: object) -> dict:
    return nag._handler({"payload": {"session_id": _SID, "cwd": str(repo), "prompt": prompt, **extra}})


@pytest.mark.parametrize(
    "prompt", ["build a nightly pipeline", "please add " + "x" * 240], ids=["cue", "long"]
)
def test_a_novel_prompt_opens_a_turn_and_draws_no_nag(repo: Path, prompt: str) -> None:
    assert _fire(repo, prompt) == {}
    assert (_sdir(repo) / "em-turn-state.json").is_file()
    assert not (_sdir(repo) / "em-engine-nag-barked.txt").exists()


def test_every_accepted_prompt_opens_a_task_turn_and_reaps_old_markers(repo: Path) -> None:
    _sdir(repo).mkdir(parents=True)
    (_sdir(repo) / "em-turn-submitted-old").touch()
    assert _fire(repo, "what time is it") == {}
    state = json.loads((_sdir(repo) / "em-turn-state.json").read_text(encoding="utf-8"))
    assert state["task"] is True and state["submitted"] is False and state["turn_id"]
    assert not (_sdir(repo) / "em-turn-submitted-old").exists()


@pytest.mark.parametrize(
    "extra",
    [
        {"env": {"COORDINATOR_AGENT_ROLE": "worker"}},
        {"env": {"COORDINATOR_AGENT_WORKER": "1"}},
        {"agent_id": "a1"},
        {"prompt": "WORKER ROLE build a nightly pipeline"},
        {"prompt": "<task-notification> build a nightly pipeline"},
        {"session_id": "../x"},
    ],
)
def test_non_em_and_harness_payloads_are_silent(repo: Path, extra: dict) -> None:
    assert _fire(repo, **extra) == {}
    assert not _sdir(repo).exists()


def test_the_turn_says_whether_an_engine_free_skill_was_invoked(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = repo / "plugin"
    for name, role in (("free", "engine-role: none\n"), ("plain", "")):
        skill = plugin / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\n{role}---\n", encoding="utf-8")
    monkeypatch.setattr(skill_engine_role, "resolve_plugin_root", lambda: str(plugin))

    assert _fire(repo, "/coordinator:free build a nightly pipeline") == {}
    assert skill_engine_role.engine_free_in_force(str(repo), _SID) is True

    assert _fire(repo, "/coordinator:plain build a nightly pipeline") == {}
    assert skill_engine_role.engine_free_in_force(str(repo), _SID) is False


def test_dispatched_child_is_silent(repo: Path) -> None:
    child = _sdir(repo).parent / ".agents" / _SID
    child.mkdir(parents=True)
    (child / "em-session-id.txt").write_text("parent", encoding="utf-8")
    assert _fire(repo) == {}


@pytest.mark.parametrize("payload", [{"tool_name": "Read"}, {"prompt": 7}, "junk", {"payload": []}])
def test_unrelated_or_malformed_payload_is_silent(payload: object) -> None:
    assert nag._handler(payload) == {}


def test_session_facts_come_from_payload_env_not_os_environ(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "worker")
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    assert _fire(repo) == {}
    assert (_sdir(repo) / "em-turn-state.json").is_file()
