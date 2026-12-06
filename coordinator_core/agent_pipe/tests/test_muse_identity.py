"""A Muse-hosted EM's identity never reaches the agents it fires through agent_pipe."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe import __main__ as relay
from coordinator_core.agent_pipe import peer
from coordinator_core.codex_runner import codex_spawn_env
from coordinator_core.codex_runner.identity_env import independent_child_env
from coordinator_core.install import host_registry
from coordinator_core.ops import agent_pipe as op
from coordinator_core.session import core as session_core

PARENT = "muse-em-attributable"
MUSE_EM_IDENTITY = {
    "CODEX_THREAD_ID": "em-codex-thread",
    "COORDINATOR_AGENT_SESSION": "muse-em-session",
    "COORDINATOR_AGENT_VENDOR": "muse",
    "COORDINATOR_AGENT_MODEL": "muse-wonder-1.0",
}


@pytest.fixture
def muse_em(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    for key, value in MUSE_EM_IDENTITY.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(session_core, "attributable_session_id", lambda cwd=None: PARENT)
    monkeypatch.setattr(codex_spawn_env, "shape_codex_child", lambda env, **kw: env)
    monkeypatch.setattr(codex_spawn_env, "writeback_codex_auth", lambda env: None)


def test_muse_exec_argv_places_the_profile_reduction_before_the_session_and_prompt() -> None:
    from coordinator_core.agent_pipe.muse import muse_exec_argv
    from coordinator_core.agent_pipe.start_context import reduction

    cut = list(reduction("muse", "read"))
    argv = muse_exec_argv("P", "sid", profile="read")
    assert cut and all(argv.count(t) == 1 for t in cut)
    assert argv.index(cut[0]) < argv.index("--session-id") and argv[-1] == "P"
    assert not set(cut) & set(muse_exec_argv("P", "sid"))


def _assert_worker(env: dict, provider: str) -> None:
    assert "CODEX_THREAD_ID" not in env
    assert "COORDINATOR_AGENT_SESSION" not in env
    assert "COORDINATOR_AGENT_MODEL" not in env
    assert env["COORDINATOR_AGENT_ROLE"] == "worker"
    assert env["COORDINATOR_AGENT_VENDOR"] == provider != "muse"
    assert env["COORDINATOR_PARENT_SESSION_ID"] == PARENT


def test_muse_is_a_provider_kind_outside_the_roster_pair_and_not_an_engine_host() -> None:
    assert host_registry.spec("muse").engine_host is False
    from coordinator_core.agent_pipe import contract, peer, reviewer_provider, reviewer_run, worker_mode
    assert "muse" not in contract.AGENTS and "muse" in contract.KINDS
    assert "muse" in reviewer_provider.OPUS_EQUIVALENT_MODELS and "muse" in reviewer_run._PROVIDERS
    assert "muse" in worker_mode.WORKER_ARGV and callable(peer.muse_participant)


def test_relay_participant_of_a_muse_em_is_a_worker_that_names_muse(monkeypatch, muse_em) -> None:
    env = peer._Relay._participant_env(peer.muse_participant("mu", "hi"))
    assert env["COORDINATOR_AGENT_VENDOR"] == "muse" and env["COORDINATOR_AGENT_ROLE"] == "worker"
    assert env["COORDINATOR_PARENT_SESSION_ID"] == PARENT
    assert "CODEX_THREAD_ID" not in env and "COORDINATOR_AGENT_SESSION" not in env and "COORDINATOR_AGENT_MODEL" not in env


@pytest.mark.parametrize("extra", [{"prompt": "hi"}, {"conversation": "c", "text": "t"}],
                         ids=["fresh", "resumed"])
def test_op_spawn_from_a_muse_em_hands_the_worker_process_a_worker_env(tmp_path, monkeypatch, muse_em, extra) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(op.subprocess, "Popen", lambda argv, **kw: calls.append(kw) or SimpleNamespace(pid=1))
    out = op._spawn("agent_pipe.test", {"agent": "codex", "reply_to": "s1"}, dict(extra))
    request = json.loads((tmp_path / "home" / "agent-pipe" / "runs" / out["run_id"] / "request.json")
                         .read_text(encoding="utf-8"))
    assert request["caller_session_id"] == PARENT
    _assert_worker(calls[0]["env"], "codex")


@pytest.mark.parametrize("extra", [{"prompt": "hi"}, {"conversation": "c", "text": "t"}],
                         ids=["fresh", "resumed"])
def test_relay_child_of_a_muse_em_is_a_worker(tmp_path, monkeypatch, muse_em, extra) -> None:
    captured: list[dict] = []
    child = SimpleNamespace(stdout=[], wait=lambda: 0, poll=lambda: 0)
    monkeypatch.setattr(relay.subprocess, "Popen", lambda *a, **kw: captured.append(kw) or child)
    adapter = SimpleNamespace(spawn_argv=lambda p: ["fake"], resume_argv=lambda *a: ["fake"], parse_line=lambda s: None)
    monkeypatch.chdir(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    relay._run_child(run_dir, {"agent": "antigravity", "reply_to": "r", "caller_session_id": PARENT, **extra},
                     adapter, "antigravity", "r")
    _assert_worker(captured[0]["env"], "agy")


def test_independent_child_env_scrubs_a_muse_parent_env() -> None:
    env = independent_child_env({**MUSE_EM_IDENTITY, "XDG_CONFIG_HOME": "/cfg", "PATH": "/bin"},
                                provider="codex", role="worker", parent=PARENT)
    _assert_worker(env, "codex")
    assert env["XDG_CONFIG_HOME"] == "/cfg" and env["PATH"] == "/bin"
