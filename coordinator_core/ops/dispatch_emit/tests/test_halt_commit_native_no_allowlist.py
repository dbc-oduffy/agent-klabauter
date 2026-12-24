"""A completion notice reaches the live submitting session, and the halt commit runs in the native run with no headless allowlist."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import bridge, mailbox
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.workflow_fire import headless_agents
from coordinator_core.session import core, harness_registry

LIVE = "1f0221b5-1ccb-44d6-85c5-0d2da870bd9f"


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))


def _record() -> harness_registry.RegistryRecord:
    return harness_registry.RegistryRecord(pid=4242, start_epoch=1_700_000_000.0, cwd="/x", name="em")


def _notice() -> bridge.BridgeMessage:
    return bridge.make_message("workflow.fire", LIVE, "fire 23b2dda0 exited")


def test_live_submitting_session_without_roster_binding_receives_the_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness_registry, "lookup", lambda sid: _record() if sid == LIVE else None)
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, lstart="", epoch="": True)

    delivery = bridge.route(_notice())

    assert delivery.status == "delivered", (delivery.status, delivery.reason)
    [line] = [json.loads(x) for x in mailbox.drain(LIVE)]
    assert "fire 23b2dda0 exited" in line["content"] and line["to_session"] == LIVE


def test_unknown_or_dead_session_stays_unroutable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness_registry, "lookup", lambda sid: None)
    assert bridge.route(_notice()).status == "unroutable"

    monkeypatch.setattr(harness_registry, "lookup", lambda sid: _record())
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, lstart="", epoch="": False)
    gone = bridge.route(_notice())
    assert (gone.status, gone.reason) == ("unroutable", "no binding")


def test_halt_commit_step_is_a_native_agent_call_with_no_headless_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "params_writer_bound", lambda *_a, **_k: True)
    monkeypatch.setattr(headless_agents, "_host_os_name", lambda: "nt")

    fn = ask_compose._halt_record_commit_fn(
        head="H", anchor="A", script_path="s.mjs", repo_root="REPO", run_id="run-1")

    assert "await agent(" in fn and "label: 'halt-commit'" in fn.replace('"', "'")
    assert "coordinator-invoke dispatch.land_run --params-file" in fn
    for headless_marker in ("claude -p", "--allowedTools", "PowerShell(coordinator-invoke", "headless"):
        assert headless_marker not in fn


@pytest.mark.parametrize("backend_os", ["nt", "posix"])
def test_headless_claude_worker_grants_no_coordinator_invoke_entry(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend_os: str) -> None:
    seen: list[list[str]] = []

    def run(argv, prompt, **_kw):
        seen.append(list(argv))
        raise headless_agents.AgentFailed("stop after argv")

    monkeypatch.setenv("COORDINATOR_PERMISSION_MODE", "acceptEdits")
    monkeypatch.setattr(headless_agents, "_host_os_name", lambda: backend_os)
    monkeypatch.setattr(headless_agents.shutil, "which", lambda *_a, **_k: sys.executable)
    monkeypatch.setattr(headless_agents, "_run_admitted", run)
    with pytest.raises(headless_agents.AgentFailed):
        headless_agents.run_agent("x", {"mcpServers": []}, repo_root=tmp_path, artifact_dir=tmp_path / "agent", backend="claude")

    argv = seen[0]
    assert not any("coordinator-invoke" in a for a in argv)
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
