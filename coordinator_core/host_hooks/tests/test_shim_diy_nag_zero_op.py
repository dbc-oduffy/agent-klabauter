"""Zero-op replay: a non-Claude EM that hand-edits and never invokes an op is nagged through the shim, never denied."""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from coordinator_core import warp_fire
from coordinator_core._data_root import engine_data_root
from coordinator_core.host_hooks import shim
from coordinator_core.session import op_dispatch_nag as nag
from coordinator_core.warm import telemetry

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NAG = "NAG-TEXT"
REAL_NAG_TEXT = warp_fire.nag_text


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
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
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
                          creationflags=_NO_WINDOW).stdout.strip()
    for i in range(3):
        (root / f"f{i}.txt").write_text("b\n" * 40)
    monkeypatch.setattr(nag.xs_lane_budget, "lane_path", lambda r, sid: tmp_path / "hub" / sid / "lane.json")
    # The dirt above is every session's own hand edit: the lane record attributes it to the caller.
    monkeypatch.setattr(
        nag.xs_lane_budget, "read_lane",
        lambda r, sid: {"kind": "xs", "state": "open", "base_sha": base, "paths": ["f0.txt", "f1.txt", "f2.txt"]},
    )
    monkeypatch.setattr(warp_fire, "nag_text", lambda *args, **kwargs: NAG)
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


def _shows_nag(host, out):
    if host == "agy":
        # An `ask` is auto-approved under agy -p; the nag is an explicit allow stashed for the next PreInvocation.
        return out.get("decision") == "allow" and "injectSteps" not in out and NAG in str(out.get("reason"))
    return NAG in str(out) and "deny" not in str(out)


@pytest.mark.parametrize("engine", ["down", "allow"])
@pytest.mark.parametrize("host", ["codex", "agy", "grok"])
def test_zero_op_session_gets_advisory_then_throttled(monkeypatch, repo, host, engine):
    monkeypatch.setattr(shim, "_dial", lambda request: None if engine == "down" else {"result": {}})
    first = shim.run(host, json.dumps(_payload(host, repo, "zero-op")))
    assert _shows_nag(host, first), first
    shim.mark_if_delivered(shim.take_pending_nag(), first)
    spawns = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: spawns.append(a) or real(*a, **k))
    second = shim.run(host, json.dumps(_payload(host, repo, "zero-op")))
    assert not _shows_nag(host, second), second
    assert spawns == []


@pytest.mark.parametrize("issued", [False, True])
def test_codex_zero_op_delivers_the_shared_submit_command(monkeypatch, tmp_path, repo, issued):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    monkeypatch.chdir(foreign)
    monkeypatch.setattr(warp_fire, "_platform", "darwin")
    monkeypatch.delenv("COORDINATOR_HOST_SUBMIT_SOCKET", raising=False)
    if issued:
        monkeypatch.setenv("COORDINATOR_HOST_SUBMIT_SOCKET", str(tmp_path / "submit.sock"))
    monkeypatch.setattr(warp_fire, "nag_text", REAL_NAG_TEXT)
    monkeypatch.setattr(warp_fire, "_counter_dir", lambda: tmp_path / "counters")
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}})
    spawns = []
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: spawns.append(args))
    payload = json.dumps(_payload("codex", repo, "ordinary-em"))
    first = shim.run("codex", payload)
    output = first["hookSpecificOutput"]
    assert output.get("permissionDecision", "allow") == "allow"
    assert spawns == []
    text = output["additionalContext"]
    if issued:
        assert "`coordinator-invoke engine_ask.submit --params-file .coordinator-local/em-submit.json`" in text
        assert '"ask_source":"pm"' not in text
    else:
        assert warp_fire.codex_ask_command("<verbatim PM ask>", "<CODEX_SESSION_ID>") in text
        assert '"ask_source":"pm"' in text
    shim.mark_if_delivered(shim.take_pending_nag(), first)
    assert "engine_ask.submit" not in str(shim.run("codex", payload))
    assert spawns == []


@pytest.mark.parametrize("host", ["codex", "agy", "grok"])
def test_session_with_no_own_edit_is_not_nagged_for_peer_dirt(monkeypatch, repo, host):
    monkeypatch.setattr(nag.xs_lane_budget, "read_lane", lambda r, sid: None)
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    assert not _shows_nag(host, shim.run(host, json.dumps(_payload(host, repo, "no-own-edit"))))


def test_engine_deny_is_untouched(monkeypatch, repo):
    deny = {"permissionDecision": "deny", "permissionDecisionReason": "no"}
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": deny})
    out = shim.run("codex", json.dumps(_payload("codex", repo, "deny-sid")))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert NAG not in str(out)


def test_existing_advisory_is_merged(monkeypatch, repo):
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {"additionalContext": "OLD"}})
    out = shim.run("codex", json.dumps(_payload("codex", repo, "merge-sid")))
    text = out["hookSpecificOutput"]["additionalContext"]
    assert "OLD" in text and NAG in text


@pytest.mark.parametrize("event", ["PostToolUse", "Stop", "SessionStart"])
def test_non_pretooluse_fire_gets_no_nag(monkeypatch, repo, event):
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {"additionalContext": "OLD"}})
    event_nag = shim._nag_text("codex", shim._adapter("codex").adapt_event({**_payload("codex", repo, "ev-sid"), "hook_event_name": event}),
                               {})
    assert event_nag == ""


def _muse_spawn_payload(root, sid, **extra):
    return {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": str(root),
            "tool_name": "subagent_spawn", "tool_input": {"role": "greeter", "objective": "hi"}, **extra}


def test_muse_subagent_spawn_gets_assignment_advisory_and_no_deny(monkeypatch, repo):
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}})
    out = shim.run("muse", json.dumps(_muse_spawn_payload(repo, "spawn-sid")))
    hook = out["hookSpecificOutput"]
    assert hook["permissionDecision"] == "allow" and NAG in hook["additionalContext"]


@pytest.mark.parametrize("host,tool", [("codex", "spawn_agent"), ("grok", "spawn_subagent"), ("agy", "invoke_subagent")])
def test_non_claude_spawn_tools_get_the_assignment_advisory(monkeypatch, repo, host, tool):
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}})
    payload = {"hook_event_name": "PreToolUse", "session_id": f"spawn-{host}", "cwd": str(repo),
               "tool_name": tool, "tool_input": {"prompt": "do work"}}
    if host == "agy":
        payload = {"conversationId": f"spawn-{host}", "workspacePaths": [str(repo)],
                   "toolCall": {"name": tool, "args": {"prompt": "do work"}}}
    out = shim.run(host, json.dumps(payload))
    assert NAG in str(out) and "deny" not in str(out)


def test_muse_subagent_spawn_worker_event_gets_no_advisory(monkeypatch, repo):
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}})
    out = shim.run("muse", json.dumps(_muse_spawn_payload(repo, "spawn-worker", agent_id="child")))
    assert NAG not in str(out) and "deny" not in str(out)


def test_subagent_fire_gets_no_nag(monkeypatch, repo):
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}})
    payload = {**_payload("codex", repo, "sub-sid"), "agent_id": "child"}
    assert NAG not in str(shim.run("codex", json.dumps(payload)))


def _write_payload(host, root, sid):
    if host == "agy":
        return {"conversationId": sid, "workspacePaths": [str(root)],
                "toolCall": {"name": "write_file", "args": {"TargetFile": str(root / "f0.txt"), "CodeContent": "c"}}}
    tool = {"codex": "apply_patch", "grok": "write_file"}[host]
    return {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": str(root), "tool_name": tool,
            "tool_input": {"path": str(root / "f0.txt"), "file_path": str(root / "f0.txt"), "content": "c"}}


@pytest.mark.parametrize("host", ["codex", "agy", "grok"])
def test_cold_engine_write_nags_without_the_cold_chain(monkeypatch, repo, host):
    """A warm miss on a hand-edit answers the nag before the ~800ms cold guard chain, which the host guard's
    500ms wall killed every time (goal-1 probes, 2026-11-14: no nag on agy, grok or codex)."""
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    monkeypatch.setattr(shim, "_cold_verdict", lambda *a, **k: pytest.fail("cold chain ran before the nag"))
    out = shim.run(host, json.dumps(_write_payload(host, repo, "cold-write")))
    assert _shows_nag(host, out), out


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
def test_cold_em_product_write_is_denied_when_the_engine_timed_out(monkeypatch, repo, host):
    _cold_deny_fixture(monkeypatch, repo, timed_out=True)
    out = shim.run(host, _cold_write(host, repo, "cold-timeout-" + host))
    assert "hand write denied" in str(out), out


@pytest.mark.parametrize("host", ["codex", "agy", "grok"])
def test_cold_em_product_write_is_admitted_only_once_the_engine_stays_unreachable(monkeypatch, repo, host):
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


def test_cold_read_only_command_nags_and_leaves_no_engine_failure_record(monkeypatch, repo):
    from coordinator_core.session import engine_route_state

    monkeypatch.setattr(shim, "_dial", lambda request: None)
    sid = "cold-ls"
    out = shim.run("codex", json.dumps(_payload("codex", repo, sid)))
    assert _shows_nag("codex", out)
    assert not engine_route_state.terminal_engine_failure_recovery_authorized(str(repo), sid)


def _stamp(tmp_path, sid):
    return tmp_path / "hub" / sid / nag._STAMP_FILENAME


def _drive_main(monkeypatch, capsys, host, root, sid):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_payload(host, root, sid))))
    assert shim.main(["--host", host]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("host", ["codex", "agy", "grok"])
def test_stamp_absent_after_run_and_present_after_main_writes_the_nag(monkeypatch, repo, tmp_path, capsys, host):
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    sid = f"stamp-{host}"
    writes = []
    real_write = shim.sys.stdout.write
    monkeypatch.setattr(shim.sys.stdout, "write", lambda text: writes.append(_stamp(tmp_path, sid).exists()) or real_write(text))
    out = _drive_main(monkeypatch, capsys, host, repo, sid)
    assert _shows_nag(host, out)
    assert writes == [False]
    assert _stamp(tmp_path, sid).exists()


def test_main_stamps_nothing_when_the_answer_carries_no_nag(monkeypatch, repo, tmp_path, capsys):
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    monkeypatch.setattr(shim, "run", lambda host, text: shim.neutral_fallback(host))
    shim._pending[:] = [(str(repo), "no-nag-sid", NAG)]
    _drive_main(monkeypatch, capsys, "codex", repo, "no-nag-sid")
    assert not _stamp(tmp_path, "no-nag-sid").exists()


def test_main_stamps_nothing_when_the_pending_nag_was_not_merged(monkeypatch, repo, tmp_path, capsys):
    monkeypatch.setattr(shim, "_dial", lambda request: {"result": {}})
    monkeypatch.setattr(shim, "run", lambda host, text: {"hookSpecificOutput": {"additionalContext": "OTHER"}})
    monkeypatch.setattr(shim, "take_pending_nag", lambda: (str(repo), "dropped-sid", NAG))
    _drive_main(monkeypatch, capsys, "codex", repo, "dropped-sid")
    assert not _stamp(tmp_path, "dropped-sid").exists()


def _load_guard():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "unimatrix-host-guard.py"
    spec = importlib.util.spec_from_file_location("unimatrix_host_guard_nag", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _drive_guard(monkeypatch, capsys, repo, sid, budget=None):
    import io

    guard = _load_guard()
    monkeypatch.setattr(guard, "_load_shim", lambda root: shim)
    if budget is not None:
        monkeypatch.setattr(guard, "DEFAULT_BUDGET_SECS", budget)
        monkeypatch.setattr(guard.guard, "__defaults__", (budget, None))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_payload("grok", repo, sid))))
    guard.main(["--host", "grok", "--engine-root", str(repo)])
    return json.loads(capsys.readouterr().out.strip())


def test_host_guard_stamps_after_it_writes_the_grok_nag(monkeypatch, repo, tmp_path, capsys):
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    out = _drive_guard(monkeypatch, capsys, repo, "guard-sid")
    assert _shows_nag("grok", out)
    assert _stamp(tmp_path, "guard-sid").exists()


def test_grok_guard_default_budget_delivers_nag_as_hook_additional_context(monkeypatch, repo, tmp_path, capsys):
    guard_mod = _load_guard()
    assert guard_mod.DEFAULT_BUDGET_SECS == 0.5
    monkeypatch.setattr(nag, "advisory_for_dispatch", lambda root, sid, env=None, *a, **k: "STUB-NAG")
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    out = _drive_guard(monkeypatch, capsys, repo, "guard-ctx-sid")
    hook = out["hookSpecificOutput"]
    assert hook["permissionDecision"] == "allow"
    assert "STUB-NAG" in hook["additionalContext"]
    assert _stamp(tmp_path, "guard-ctx-sid").exists()


def test_grok_guard_without_advisory_carries_no_additional_context(monkeypatch, repo, tmp_path, capsys):
    monkeypatch.setattr(nag, "advisory_for_dispatch", lambda root, sid, env=None, *a, **k: "")
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    out = _drive_guard(monkeypatch, capsys, repo, "guard-noctx-sid")
    assert "STUB-NAG" not in str(out)
    assert "additionalContext" not in str(out)
    assert not _stamp(tmp_path, "guard-noctx-sid").exists()


def test_host_guard_timeout_writes_no_nag_and_no_stamp(monkeypatch, repo, tmp_path, capsys):
    import threading

    release = threading.Event()
    real_run = shim.run
    monkeypatch.setattr(shim, "run", lambda host, text: (real_run(host, text), release.wait(5))[0])
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    try:
        out = _drive_guard(monkeypatch, capsys, repo, "guard-timeout", budget=0.2)
    finally:
        release.set()
    assert not _shows_nag("grok", out)
    assert not _stamp(tmp_path, "guard-timeout").exists()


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
def test_muse_and_mistral_zero_op_session_gets_the_advisory_and_no_deny(monkeypatch, repo, isolated_state, host, engine):
    monkeypatch.setattr(shim, "_dial", lambda request: None if engine == "down" else {"result": {}})
    out = shim.run(host, json.dumps(_muse_mistral_payload(host, repo, "mm-" + host)))
    assert NAG in str(out) and "deny" not in str(out), out
    if host == "mistral":
        assert out == {"decision": "allow", "reason": NAG}
        stash = isolated_state / "settings-home" / "unimatrix" / "vibe-advisories" / "mm-mistral"
        assert [p.read_text(encoding="utf-8") for p in stash.glob("*.txt")] == [NAG]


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


def _apply_patch_payload(root, sid, **extra):
    patch = "*** Begin Patch\n*** Add File: %s\n+x = 1\n*** End Patch" % (root / "new.py").as_posix()
    return {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": str(root), "tool_name": "apply_patch",
            "tool_input": {"command": patch}, **extra}


@pytest.mark.parametrize("engine", ["down", "allow"])
def test_codex_apply_patch_draws_the_write_nudge_and_a_subagent_does_not(monkeypatch, repo, engine):
    from coordinator_core.write_guards import nudge_em_code_dispatch as write_guard

    seen = []

    def fake(event):
        seen.append(event["tool_name"])
        return None if event.get("agent_id") else {"additionalContext": "WRITE-NUDGE"}

    monkeypatch.setattr(write_guard, "check", fake)
    monkeypatch.setattr(shim, "_nag_text", lambda *args: "")
    monkeypatch.setattr(shim, "_dial", lambda request: None if engine == "down" else {"result": {}})
    out = shim.run("codex", json.dumps(_apply_patch_payload(repo, "patch-sid")))
    assert "WRITE-NUDGE" in str(out) and seen == ["Write"]
    quiet = shim.run("codex", json.dumps(_apply_patch_payload(repo, "patch-sub", agent_id="child")))
    assert "WRITE-NUDGE" not in str(quiet)
