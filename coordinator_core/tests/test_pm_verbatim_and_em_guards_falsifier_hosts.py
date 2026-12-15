"""Cross-host falsifier for the EM hand-write hard-deny: `warm_guard.evaluate` and the cold `host_hooks.shim.run`
answer for claude, codex, agy, grok, mistral and muse. An EM product write is hard-denied, a worker write draws
nothing, and a PM hand-work turn admits the write inside the XS lane. The EM's native spawn draws the
engine-first steer on every host; a worker never does.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

SID = "sess-falsifier-hosts"
FOREIGN = ["codex", "agy", "grok", "mistral", "muse"]
ROUTES = ["warm", "cold"]
SPAWNS = [("claude", "Agent"), ("codex", "spawn_agent"), ("agy", "invoke_subagent"), ("grok", "spawn_subagent"),
          ("mistral", "agents.spawn"), ("muse", "spawn_agent")]
OLD, NEW = "a = 1\n", "a = 2\n"


@pytest.fixture
def em_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import coordinator_core.machine_profile as mp
    from coordinator_core.host_hooks import shim
    from coordinator_core.hooks import _em_write_budget as leaf
    from coordinator_core.hooks import flag_em_poll_in_flight as fl
    from coordinator_core.hooks import nudge_em_code_dispatch as mod

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "state" / "handoffs").mkdir(parents=True)
    (repo / "scratch").mkdir()
    (repo / "pkg").mkdir()
    (repo / "pkg" / "mod.py").write_text(OLD, encoding="utf-8")
    for target in (mod, leaf):
        monkeypatch.setattr(target, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(mp, "guard_level", lambda name: "warn")
    monkeypatch.setattr(fl, "session_workflow_run_ids", lambda sid: [])
    monkeypatch.setattr(shim, "_budgeted", lambda request, budget: ({}, False))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "warm"))
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    from coordinator_core.session import xs_lane_budget as xlb

    monkeypatch.setattr(xlb, "increment_code_streak", lambda root, sid: xlb.CONSECUTIVE_LIMIT)
    return repo


def _raw(host: str, repo: Path, *, worker: bool = False, new: str = NEW) -> dict:
    """The host's own PreToolUse payload for one product-file edit; `worker` adds that host's subagent marker."""
    path = str(repo / "pkg" / "mod.py")
    if host == "agy":
        payload = {"conversationId": SID, "workspacePaths": [str(repo)], "stepIdx": 3,
                   "toolCall": {"name": "write_file", "args": {"Path": path, "Content": new}}}
        return {**payload, "agentId": "worker-1"} if worker else payload
    base = {"hook_event_name": "PreToolUse", "session_id": SID, "cwd": str(repo)}
    if host == "mistral":
        payload = {**base, "hook_event_name": "pre_tool", "parent_session_id": None, "tool_name": "file_system.write_file",
                   "tool_input": {"file_path": path, "content": new}}
        return {**payload, "parent_session_id": "parent-1"} if worker else payload
    if host == "muse":
        payload = {**base, "tool_name": "write_file", "tool_input": {"path": path, "content": new}}
        return {**payload, "subagentType": "worker"} if worker else payload
    payload = {**base, "tool_name": "Edit", "tool_input": {"file_path": path, "old_string": OLD, "new_string": new}}
    return {**payload, "agent_id": "worker-1"} if worker else payload


def _denies(answer) -> bool:
    if isinstance(answer, dict):
        if answer.get("permissionDecision") == "deny" or answer.get("decision") == "deny":
            return True
        return any(_denies(v) for v in answer.values() if isinstance(v, dict))
    return False


def _warm(host: str, raw: dict) -> dict:
    from coordinator_core.host_hooks import shim
    from coordinator_core.ops import warm_guard_evaluate

    adapter = shim._adapter(host)
    engine_event = shim._with_caller_env(adapter.engine_event(adapter.adapt_event(raw)))
    return asyncio.run(warm_guard_evaluate._warm_guard_evaluate({"payload": engine_event}))


def _cold(host: str, raw: dict) -> dict:
    from coordinator_core.host_hooks import shim

    return shim.run(host, json.dumps(raw))


def _drive(route: str, host: str, raw: dict) -> dict:
    return (_warm if route == "warm" else _cold)(host, raw)


def _pm_turn(repo: Path, text: str) -> None:
    from coordinator_core.session_hub_path import session_dir_for

    sdir = session_dir_for(repo / ".git", SID)
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "pm_turns.jsonl").write_text(json.dumps({"turn": 0, "prompt": text}) + "\n", encoding="utf-8")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("host", FOREIGN)
def test_an_em_product_write_is_hard_denied_on_every_host(em_repo, host, route):
    assert _denies(_drive(route, host, _raw(host, em_repo)))


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("host", FOREIGN)
def test_a_worker_write_draws_no_deny_and_no_engine_nag(em_repo, host, route):
    answer = _drive(route, host, _raw(host, em_repo, worker=True))
    assert not _denies(answer)
    assert "engine_ask.submit" not in json.dumps(answer)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("host", FOREIGN)
def test_a_pm_hand_work_turn_admits_a_small_write_inside_the_xs_lane(em_repo, host, route):
    assert _denies(_drive(route, host, _raw(host, em_repo)))
    _pm_turn(em_repo, "do it yourself, edit directly")
    assert not _denies(_drive(route, host, _raw(host, em_repo)))


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("host", FOREIGN)
def test_a_negated_pm_hand_work_phrase_does_not_admit_the_write(em_repo, host, route):
    _pm_turn(em_repo, "never do it yourself")
    assert _denies(_drive(route, host, _raw(host, em_repo)))


@pytest.mark.parametrize("host", FOREIGN)
def test_terminal_engine_failure_recovery_admits_the_em_write(em_repo, host):
    from coordinator_core.session import engine_route_state as ers

    assert _denies(_cold(host, _raw(host, em_repo)))
    assert ers.record_engine_failure(em_repo, SID, "staged_prompt_write_indeterminate")
    assert not _denies(_cold(host, _raw(host, em_repo)))


def _claude_write(repo: Path, **extra) -> dict:
    from coordinator_core.hooks import preuse_write_dispatch

    payload = {"tool_name": "Edit", "session_id": SID, "cwd": str(repo), "hook_event_name": "PreToolUse",
               "tool_input": {"file_path": str(repo / "pkg" / "mod.py"), "old_string": OLD, "new_string": NEW}, **extra}
    return preuse_write_dispatch._run_chain(payload)


def test_claude_em_write_is_denied_and_a_worker_write_is_not(em_repo):
    assert _denies(_claude_write(em_repo))
    assert not _denies(_claude_write(em_repo, agent_id="worker-1"))


def test_claude_pm_hand_work_turn_admits_the_write_and_a_failure_record_admits_it(em_repo):
    from coordinator_core.session import engine_route_state as ers

    assert _denies(_claude_write(em_repo))
    _pm_turn(em_repo, "do it yourself")
    assert not _denies(_claude_write(em_repo))
    _pm_turn(em_repo, "stop")
    assert _denies(_claude_write(em_repo))
    assert ers.record_engine_failure(em_repo, SID, "staged_prompt_write_indeterminate")
    assert not _denies(_claude_write(em_repo))


def test_claude_preuse_bash_dispatch_denies_an_em_shell_write_and_spares_a_worker(em_repo):
    from coordinator_core.hooks import preuse_bash_dispatch

    command = "printf 'a = 2\\n' > pkg/mod.py"

    def run(**extra) -> dict:
        payload = {"tool_name": "Bash", "session_id": SID, "cwd": str(em_repo), "hook_event_name": "PreToolUse",
                   "tool_input": {"command": command}, **extra}
        return preuse_bash_dispatch._run_chain(payload)

    assert _denies(run())
    assert not _denies(run(agent_id="worker-1"))


def _spawn(route: str, host: str, tool: str, repo: Path, **extra) -> str:
    from coordinator_core.host_hooks import tool_policy

    payload = {"tool_name": tool, "host": host, "cwd": str(repo), "session_id": SID,
               "tool_input": {"message": "implement the fix in foo.py", "prompt": "implement the fix in foo.py"}, **extra}
    if route == "warm":
        answer = asyncio.run(_warm_policy(payload))
    else:
        answer = tool_policy.evaluate(payload)
    return json.dumps(answer)


async def _warm_policy(payload: dict) -> dict:
    from coordinator_core.ops import warm_guard_evaluate

    return await warm_guard_evaluate._warm_guard_evaluate({"payload": payload})


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("host,tool", [s for s in SPAWNS if s[0] != "claude"])
def test_an_em_native_spawn_is_steered_to_the_engine_and_a_worker_spawn_is_not(em_repo, host, tool, route):
    assert "engine_ask.submit" in _spawn(route, host, tool, em_repo)
    assert "engine_ask.submit" not in _spawn(route, host, tool, em_repo, agent_id="worker-1")
    assert "engine_ask.submit" not in _spawn(route, host, tool, em_repo, env={"COORDINATOR_AGENT_WORKER": "1"})


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("host,tool", [s for s in SPAWNS if s[0] != "claude"])
def test_an_em_native_spawn_steer_speaks_once_per_session(em_repo, host, tool, route):
    assert "engine_ask.submit" in _spawn(route, host, tool, em_repo)
    assert "engine_ask.submit" not in _spawn(route, host, tool, em_repo)


def test_claude_agent_spawn_hook_steers_an_em_once_and_spares_a_worker(em_repo):
    from coordinator_core.hooks import nudge_em_agent_dispatch as hook

    payload = {"tool_name": "Agent", "session_id": SID, "cwd": str(em_repo), "tool_input": {"prompt": "implement the fix in foo.py"}}
    assert hook.evaluate({**payload, "agent_id": "worker-1"}, repo_root=em_repo) == {}
    assert "engine_ask.submit" in json.dumps(hook.evaluate(payload, repo_root=em_repo))
    assert hook.evaluate(payload, repo_root=em_repo) == {}


@pytest.mark.parametrize("host,tool", [s for s in SPAWNS if s[0] != "claude"])
def test_a_pm_turn_that_directed_native_agents_silences_the_steer(em_repo, host, tool):
    _pm_turn(em_repo, "please use native agents for this")
    assert "engine_ask.submit" not in _spawn("cold", host, tool, em_repo)


def test_no_repo_agents_md_is_edited_by_this_run():
    import subprocess

    root = Path(__file__).resolve().parents[2]
    out = subprocess.run(["git", "-C", str(root), "diff", "--stat", "--", "AGENTS.md"], capture_output=True, text=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.stdout.strip() == ""
