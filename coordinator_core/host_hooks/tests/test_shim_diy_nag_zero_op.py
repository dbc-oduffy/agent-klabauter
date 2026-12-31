"""Shim behaviour for a non-Claude EM with an over-bound hand edit: no engine nag or deny on any EM call."""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from coordinator_core.testing import git_setup
from coordinator_core._data_root import engine_data_root
from coordinator_core.host_hooks import shim
from coordinator_core.session import xs_lane_budget
from coordinator_core.warm import telemetry

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(root, *args):
    git_setup.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True, creationflags=_NO_WINDOW)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for i in range(3):
        (root / f"f{i}.txt").write_text("a\n" * 5)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    base = git_setup.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
                          creationflags=_NO_WINDOW).stdout.strip()
    for i in range(3):
        (root / f"f{i}.txt").write_text("b\n" * (xs_lane_budget.BUDGET_LINES // 2))
    monkeypatch.setattr(xs_lane_budget, "lane_path", lambda r, sid: tmp_path / "hub" / sid / "lane.json")
    # The dirt above is every session's own hand edit: the lane record attributes it to the caller.
    monkeypatch.setattr(
        xs_lane_budget, "read_lane",
        lambda r, sid: {"kind": "xs", "state": "open", "base_sha": base, "paths": ["f0.txt", "f1.txt", "f2.txt"]},
    )
    for key in ("COORDINATOR_AGENT_PROVIDER", "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_ROLE",
                "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "AGY_SESSION_ID", "COORDINATOR_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(telemetry, "record_degrade", lambda **kw: None)
    return root


def _payload(host, root, sid):
    if host == "agy":
        return {"conversationId": sid, "workspacePaths": [str(root)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
    return {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": str(root),
            "tool_name": "exec_command" if host == "codex" else "Bash", "tool_input": {"command": "ls"}}


def _assert_no_engine_ask(out):
    text = str(out)
    assert "engine_ask" not in text and "Engine-first" not in text and "'deny'" not in text, out


@pytest.mark.parametrize("engine", ["down", "allow"])
@pytest.mark.parametrize("host", ["codex", "agy", "grok"])
def test_zero_op_session_gets_no_engine_nag(monkeypatch, repo, host, engine):
    monkeypatch.setattr(shim, "_dial", lambda request: None if engine == "down" else {"result": {}})
    _assert_no_engine_ask(shim.run(host, json.dumps(_payload(host, repo, "zero-op"))))


@pytest.mark.parametrize("host,tool", [("muse", "subagent_spawn"), ("codex", "spawn_agent"),
                                       ("grok", "spawn_subagent")])
def test_spawn_tools_get_no_assignment_advisory_from_the_shim(monkeypatch, repo, host, tool):
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}})
    payload = {"hook_event_name": "PreToolUse", "session_id": f"spawn-{host}", "cwd": str(repo),
               "tool_name": tool, "tool_input": {"prompt": "do work"}}
    _assert_no_engine_ask(shim.run(host, json.dumps(payload)))


def test_warm_verdict_passes_through_unchanged(monkeypatch, repo):
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {"additionalContext": "OLD"}})
    out = shim.run("codex", json.dumps(_payload("codex", repo, "merge-sid")))
    assert out["hookSpecificOutput"]["additionalContext"] == "OLD"


def test_engine_deny_is_untouched(monkeypatch, repo):
    deny = {"permissionDecision": "deny", "permissionDecisionReason": "no"}
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": deny})
    out = shim.run("codex", json.dumps(_payload("codex", repo, "deny-sid")))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_request_forwards_the_caller_owned_identity_env(monkeypatch):
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "workflow-agent")
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", "parent-1")
    env = shim._request({"tool_name": "Bash", "tool_input": {}})["params"]["payload"]["env"]
    assert env == {"COORDINATOR_AGENT_ROLE": "workflow-agent", "COORDINATOR_AGENT_WORKER": "1",
                   "COORDINATOR_PARENT_SESSION_ID": "parent-1"}
    kept = shim._request({"env": {"COORDINATOR_AGENT_ROLE": "em"}})["params"]["payload"]["env"]
    assert kept["COORDINATOR_AGENT_ROLE"] == "em"


def test_request_env_stays_empty_without_caller_identity(monkeypatch):
    for key in shim._CALLER_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    assert shim._request({"tool_name": "Bash"})["params"]["payload"]["env"] == {}


def _write_payload(host, root, sid):
    if host == "agy":
        return {"conversationId": sid, "workspacePaths": [str(root)],
                "toolCall": {"name": "write_file", "args": {"TargetFile": str(root / "f0.txt"), "CodeContent": "c"}}}
    tool = {"codex": "apply_patch", "grok": "write_file"}[host]
    return {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": str(root), "tool_name": tool,
            "tool_input": {"path": str(root / "f0.txt"), "file_path": str(root / "f0.txt"), "content": "c"}}


def _apply_patch_payload(root, sid, **extra):
    patch = "*** Begin Patch\n*** Add File: %s\n+x = 1\n*** End Patch" % (root / "new.py").as_posix()
    return {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": str(root), "tool_name": "apply_patch",
            "tool_input": {"command": patch}, **extra}


def _cold_write(host, repo, sid):
    payload = _apply_patch_payload(repo, sid) if host == "codex" else _write_payload(host, repo, sid)
    return json.dumps(payload)


def _cold_deny_fixture(monkeypatch, repo, *, timed_out):
    from coordinator_core.write_guards import nudge_em_code_dispatch as write_guard
    from coordinator_core.session import engine_route_state

    deny = {"permissionDecision": "deny", "permissionDecisionReason": "hand write denied"}

    def check(event):
        authorized = engine_route_state.terminal_engine_failure_recovery_authorized(str(repo), event["session_id"])
        return None if authorized else deny

    monkeypatch.setattr(write_guard, "check", check)
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    monkeypatch.setattr(shim, "_budgeted", lambda request, budget: (None, timed_out))
    monkeypatch.setattr(shim, "_late_response", lambda: None)


@pytest.mark.parametrize("host", ["codex", "agy", "grok"])
def test_cold_guard_deny_is_forwarded_when_the_engine_timed_out(monkeypatch, repo, host):
    _cold_deny_fixture(monkeypatch, repo, timed_out=True)
    out = shim.run(host, _cold_write(host, repo, "cold-timeout-" + host))
    assert "hand write denied" in str(out), out


@pytest.mark.parametrize("host", ["codex", "agy", "grok"])
def test_cold_guard_deny_lifts_only_once_the_engine_stays_unreachable(monkeypatch, repo, host):
    from coordinator_core.session import engine_route_state

    _cold_deny_fixture(monkeypatch, repo, timed_out=False)
    sid = "cold-down-" + host
    first = shim.run(host, _cold_write(host, repo, sid))
    assert "hand write denied" in str(first), first
    assert not engine_route_state.terminal_engine_failure_recovery_authorized(str(repo), sid)
    out = shim.run(host, _cold_write(host, repo, sid))
    assert "hand write denied" not in str(out), out
    assert engine_route_state.terminal_engine_failure_recovery_authorized(str(repo), sid)


def test_cold_worker_env_write_is_never_denied_or_recorded(monkeypatch, repo):
    from coordinator_core.session import engine_route_state

    _cold_deny_fixture(monkeypatch, repo, timed_out=False)
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    sid = "cold-worker"
    out = shim.run("codex", _cold_write("codex", repo, sid))
    assert "hand write denied" not in str(out)
    assert not engine_route_state.terminal_engine_failure_recovery_authorized(str(repo), sid)


def test_cold_read_only_command_leaves_no_engine_failure_record(monkeypatch, repo):
    from coordinator_core.session import engine_route_state

    monkeypatch.setattr(shim, "_dial", lambda request: None)
    sid = "cold-ls"
    _assert_no_engine_ask(shim.run("codex", json.dumps(_payload("codex", repo, sid))))
    assert not engine_route_state.terminal_engine_failure_recovery_authorized(str(repo), sid)


_MUSE_MISTRAL_TOOL = {"muse": "bash", "mistral": "file_system.bash"}


def _muse_mistral_payload(host, root, sid):
    return {"hook_event_name": "pre_tool" if host == "mistral" else "PreToolUse", "session_id": sid,
            "cwd": str(root), "tool_name": _MUSE_MISTRAL_TOOL[host], "tool_input": {"command": "ls"}}


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_ENGINE_DATA_ROOT", str(tmp_path / "data-root"))
    return tmp_path


@pytest.mark.parametrize("engine", ["down", "allow"])
@pytest.mark.parametrize("host", ["muse", "mistral"])
def test_muse_and_mistral_zero_op_session_gets_no_engine_nag(monkeypatch, repo, isolated_state, host, engine):
    monkeypatch.setattr(shim, "_dial", lambda request: None if engine == "down" else {"result": {}})
    _assert_no_engine_ask(shim.run(host, json.dumps(_muse_mistral_payload(host, repo, "mm-" + host))))


@pytest.mark.parametrize("host", ["muse", "mistral"])
def test_first_muse_or_mistral_call_records_the_launch_anchor_once(monkeypatch, repo, isolated_state, host):
    from coordinator_core.bash_guards import _write_bump_session_start as anchor

    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}})
    sid = "anchor-" + host
    record = engine_data_root(os.environ) / "write-bump-anchor" / sid / "write_bump_launch_cwd"
    assert not record.exists()
    shim.run(host, json.dumps(_muse_mistral_payload(host, repo, sid)))
    assert record.read_text(encoding="utf-8") == str(repo)
    calls = []
    monkeypatch.setattr(anchor, "write_session_start_record", lambda *a, **k: calls.append(a))
    shim.run(host, json.dumps(_muse_mistral_payload(host, repo / "sub", sid)))
    assert calls == []


@pytest.mark.parametrize("host", ["codex", "agy", "grok"])
def test_other_hosts_never_write_the_launch_anchor(monkeypatch, repo, isolated_state, host):
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}})
    shim.run(host, json.dumps(_payload(host, repo, "no-anchor-" + host)))
    assert not (engine_data_root(os.environ) / "write-bump-anchor").exists()


def test_a_raising_anchor_writer_never_breaks_the_answer(monkeypatch, repo, isolated_state):
    from coordinator_core.bash_guards import _write_bump_session_start as anchor

    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {"additionalContext": "OLD"}})
    monkeypatch.setattr(anchor, "write_session_start_record", lambda *a, **k: 1 / 0)
    out = shim.run("muse", json.dumps(_muse_mistral_payload("muse", repo, "boom-sid")))
    assert "OLD" in str(out)


@pytest.mark.parametrize("engine", ["down", "allow"])
def test_codex_apply_patch_draws_the_write_guard_and_a_subagent_does_not(monkeypatch, repo, engine):
    from coordinator_core.write_guards import nudge_em_code_dispatch as write_guard

    seen = []

    def fake(event):
        seen.append(event["tool_name"])
        return None if event.get("agent_id") else {"additionalContext": "WRITE-NUDGE"}

    monkeypatch.setattr(write_guard, "check", fake)
    monkeypatch.setattr(shim, "_dial", lambda request: None if engine == "down" else {"result": {}})
    out = shim.run("codex", json.dumps(_apply_patch_payload(repo, "patch-sid")))
    assert "WRITE-NUDGE" in str(out) and seen == ["Write"]
    quiet = shim.run("codex", json.dumps(_apply_patch_payload(repo, "patch-sub", agent_id="child")))
    assert "WRITE-NUDGE" not in str(quiet)
