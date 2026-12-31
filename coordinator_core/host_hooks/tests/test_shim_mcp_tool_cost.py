"""An `mcp__` call after the engine wait: no worker check, a late deny returned, nothing for an EM edit."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.host_hooks import shim
from coordinator_core.testing import git_setup
from coordinator_core.session import engine_route_state, xs_lane_budget
from coordinator_core.warm import telemetry

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_REPO = Path(__file__).resolve().parents[3]
_PERFORCE = "mcp__example_game_repo__source_control_submit"
_PLAIN = "mcp__project-rag__project_symbol"
_DENY = {"permissionDecision": "deny", "permissionDecisionReason": "late engine deny"}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "registry.local.toml").write_text("[policy]\np4_no_submit = true\n", encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    for key in ("COORDINATOR_AGENT_PROVIDER", "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_ROLE",
                "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID", "MUSE_SESSION_ID",
                "COORDINATOR_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(telemetry, "record_degrade", lambda **kw: None)


def _git(root, *args) -> str:
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, creationflags=_NO_WINDOW,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """(root, base sha, paths): three tracked files, each rewritten past the XS line bound."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    paths = ["f0.txt", "f1.txt", "f2.txt"]
    for name in paths:
        (root / name).write_text("a\n" * 5, encoding="utf-8")
    _git(root, "add", "--", *paths)
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    for name in paths:
        (root / name).write_text("b\n" * 200, encoding="utf-8")
    monkeypatch.setattr(xs_lane_budget, "lane_path", lambda r, sid: tmp_path / "hub" / sid / "lane.json")
    monkeypatch.setattr(xs_lane_budget, "read_lane", lambda r, sid: {"base_sha": base, "paths": list(paths)})
    return root, base, paths


def _payload(tool: str, cwd, **extra) -> str:
    return json.dumps({"hook_event_name": "PreToolUse", "session_id": "mcp-cost", "cwd": str(cwd),
                       "tool_name": tool, "tool_input": {}, **extra})


def _slow_dial(monkeypatch, delay: float, result: dict) -> None:
    def dial(request):
        time.sleep(delay)
        return {"result": dict(result)}

    monkeypatch.setattr(shim, "_dial", dial)


@pytest.mark.parametrize("engine", ["slow", "down"])
def test_perforce_submit_denied_without_an_engine_verdict(monkeypatch, tmp_path, engine):
    if engine == "slow":
        _slow_dial(monkeypatch, 0.6, {})
    else:
        monkeypatch.setattr(shim, "_dial", lambda request: None)
    out = shim.run("codex", _payload(_PERFORCE, tmp_path))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_an_mcp_call_runs_no_worker_check(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(engine_route_state, "is_non_em_worker_payload", lambda p: calls.append(p) or False)
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    nudge = shim._write_nudge_verdict
    in_nudge = []

    def spy(event, engine_event):
        before = len(calls)
        out = nudge(event, engine_event)
        in_nudge.append(len(calls) - before)
        return out

    monkeypatch.setattr(shim, "_write_nudge_verdict", spy)
    shim.run("codex", _payload(_PLAIN, tmp_path))
    assert in_nudge == [0] and calls == []


def test_late_engine_deny_is_returned(monkeypatch, tmp_path):
    _slow_dial(monkeypatch, 0.2, _DENY)
    out = shim.run("codex", _payload(_PLAIN, tmp_path))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_em_mcp_call_after_an_over_bound_edit_draws_nothing(monkeypatch, repo):
    root, _base, _paths = repo
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    assert shim.run("codex", _payload(_PLAIN, root)) == {}


def test_time_limits_are_unchanged():
    spec = importlib.util.spec_from_file_location(
        "_mcp_cost_guard", _REPO / "coordinator" / "bin" / "unimatrix-host-guard.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert (guard.DEFAULT_BUDGET_SECS, shim.DIAL_BUDGET_SECS, shim.LATE_VERDICT_WALL_SECS) == (0.5, 0.15, 0.30)
