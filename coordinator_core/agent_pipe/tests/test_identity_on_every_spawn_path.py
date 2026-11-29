"""Every agent_pipe and peer spawn path hands its child a worker identity, never the parent EM's."""
from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe import __main__ as relay
from coordinator_core.agent_pipe import peer
from coordinator_core.codex_runner import codex_spawn_env
from coordinator_core.ops import agent_pipe as op
from coordinator_core.session import core as session_core

EM_IDENTITY = {
    "CODEX_THREAD_ID": "em-codex-thread",
    "COORDINATOR_AGENT_SESSION": "em-agent-session",
    "CLAUDE_SESSION_ID": "em-claude-session",
}
PARENT = "em-attributable-session"


@pytest.fixture
def em_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in EM_IDENTITY.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(session_core, "attributable_session_id", lambda cwd=None: PARENT)
    monkeypatch.setattr(codex_spawn_env, "shape_codex_child", lambda env, **kw: env)
    monkeypatch.setattr(codex_spawn_env, "writeback_codex_auth", lambda env: None)


def _assert_worker(env: dict, *, parent: str | None = PARENT) -> None:
    for key in EM_IDENTITY:
        assert key not in env, f"{key} leaked into the child env"
    assert env.get("COORDINATOR_AGENT_ROLE") == "worker"
    if parent is not None:
        assert env.get("COORDINATOR_PARENT_SESSION_ID") == parent


def _main_child_env(tmp_path, monkeypatch, agent: str, extra: dict) -> dict:
    captured: list[dict] = []
    child = SimpleNamespace(stdout=[], wait=lambda: 0, poll=lambda: 0)
    monkeypatch.setattr(relay.subprocess, "Popen", lambda *a, **kw: captured.append(kw) or child)
    adapter = SimpleNamespace(spawn_argv=lambda p: ["fake"], resume_argv=lambda *a: ["fake", "r"],
                              parse_line=lambda s: None)
    monkeypatch.chdir(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    relay._run_child(run_dir, {"agent": agent, "reply_to": "r", **extra}, adapter, agent, "r")
    return captured[0]["env"]


@pytest.mark.parametrize("agent", ["codex", "antigravity"])
def test_main_fresh_child_is_a_worker(tmp_path, monkeypatch, em_env, agent) -> None:
    env = _main_child_env(tmp_path, monkeypatch, agent, {"prompt": "hi", "caller_session_id": PARENT})
    _assert_worker(env)


@pytest.mark.parametrize("agent", ["codex", "antigravity"])
def test_main_resumed_child_is_a_worker(tmp_path, monkeypatch, em_env, agent) -> None:
    env = _main_child_env(
        tmp_path, monkeypatch, agent, {"conversation": "c", "text": "t", "caller_session_id": PARENT}
    )
    _assert_worker(env)


@pytest.mark.parametrize("extra", [{"prompt": "hi"}, {"conversation": "c", "text": "t"}])
def test_op_worker_process_env_and_request_carry_the_parent(tmp_path, monkeypatch, em_env, extra) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    calls: list[dict] = []
    monkeypatch.setattr(op.subprocess, "Popen",
                        lambda argv, **kw: calls.append(kw) or SimpleNamespace(pid=4242))
    out = op._spawn("agent_pipe.test", {"agent": "codex", "reply_to": "s1"}, dict(extra))
    request = json.loads((tmp_path / "home" / "agent-pipe" / "runs" / out["run_id"] / "request.json")
                         .read_text(encoding="utf-8"))
    assert request["caller_session_id"] == PARENT
    _assert_worker(calls[0]["env"])


def _peer_child_env(monkeypatch, participant) -> dict:
    captured: list[dict] = []
    child = SimpleNamespace(pid=1, stdout=[], stdin=None)
    monkeypatch.setattr(peer.subprocess, "Popen", lambda argv, **kw: captured.append(kw) or child)
    rel = peer._Relay([participant], {}, "log", 1.0, 1.0, 1)
    assert rel._try_spawn(participant, ["fake"], subprocess.DEVNULL) is child
    assert captured[0]["env"] is not None, "child inherits the parent env wholesale"
    return captured[0]["env"]


def test_peer_codex_participant_is_a_worker(monkeypatch, em_env) -> None:
    _assert_worker(_peer_child_env(monkeypatch, peer.codex_participant("c")))


@pytest.mark.parametrize("factory", [peer.mistral_participant, peer.grok_participant, peer.agy_participant],
                         ids=["mistral", "grok", "agy"])
def test_peer_non_codex_participant_is_a_worker(monkeypatch, em_env, factory) -> None:
    env = _peer_child_env(monkeypatch, factory("p"))
    _assert_worker(env)
    assert env.get("PATH") == os.environ.get("PATH")


FAMILY_EM_IDENTITY = {
    "mistral": {"VIBE_SESSION_ID": "mistral-em-session", "COORDINATOR_AGENT_VENDOR": "mistral",
                "COORDINATOR_AGENT_MODEL": "mistral-large-em"},
    "muse": {"COORDINATOR_AGENT_SESSION": "muse-em-session", "COORDINATOR_AGENT_VENDOR": "muse",
             "COORDINATOR_AGENT_MODEL": "muse-wonder-1.0"},
}


@pytest.mark.parametrize("family", sorted(FAMILY_EM_IDENTITY))
@pytest.mark.parametrize("factory", [peer.codex_participant, peer.mistral_participant],
                         ids=["codex", "mistral"])
def test_peer_child_of_a_mistral_or_muse_em_carries_no_em_identity(monkeypatch, em_env, family, factory) -> None:
    for key, value in FAMILY_EM_IDENTITY[family].items():
        monkeypatch.setenv(key, value)
    env = _peer_child_env(monkeypatch, factory("p"))
    _assert_worker(env)
    for key in ("VIBE_SESSION_ID", "COORDINATOR_AGENT_SESSION", "COORDINATOR_AGENT_MODEL"):
        assert key not in env, f"{key} leaked from the {family} EM"
    assert env.get("COORDINATOR_AGENT_VENDOR") != "muse"


@pytest.mark.parametrize("family", sorted(FAMILY_EM_IDENTITY))
@pytest.mark.parametrize("extra", [{"prompt": "hi"}, {"conversation": "c", "text": "t"}], ids=["fresh", "resumed"])
def test_op_spawn_from_a_mistral_or_muse_em_is_a_worker(tmp_path, monkeypatch, em_env, family, extra) -> None:
    for key, value in FAMILY_EM_IDENTITY[family].items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    calls: list[dict] = []
    monkeypatch.setattr(op.subprocess, "Popen", lambda argv, **kw: calls.append(kw) or SimpleNamespace(pid=1))
    op._spawn("agent_pipe.test", {"agent": "codex", "reply_to": "s1"}, dict(extra))
    env = calls[0]["env"]
    _assert_worker(env)
    for key in ("VIBE_SESSION_ID", "COORDINATOR_AGENT_SESSION", "COORDINATOR_AGENT_MODEL"):
        assert key not in env
