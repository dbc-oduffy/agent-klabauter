"""Shim: engine verdict, neutral fallback on down/slow/error, backstop deny, degrade rows, fail-open."""
from __future__ import annotations

import io
import json
import os
import threading
import time

import pytest

from coordinator_core.bash_guards import block_push_pr_non_owned_remote as push_guard
from coordinator_core.host_hooks import shim
from coordinator_core.warm import telemetry
from pathlib import Path

CODEX_LS = {"hook_event_name": "PreToolUse", "session_id": "sess-1", "cwd": "/nonexistent-shim-cwd",
            "tool_name": "exec_command", "tool_input": {"command": "ls"}}
CODEX_PUSH = {**CODEX_LS, "tool_input": {"command": "git push https://github.com/stranger/r.git main"}}
AGY_LS = {"conversationId": "agy-1", "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
AGY_PUSH = {"conversationId": "agy-1", "toolCall": {"name": "run_command", "args": {
    "CommandLine": "git push https://github.com/stranger/r.git main"}}}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(push_guard, "_configured_prefixes", lambda: ["github.com/stranger/"])
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    rows = []
    monkeypatch.setattr(telemetry, "record_degrade", lambda **kw: rows.append(kw))
    return rows


@pytest.fixture
def rows(_env):
    return _env


def _engine(monkeypatch, response, seen=None) -> None:
    def dial(request):
        if seen is not None:
            seen.append(request)
        return response

    monkeypatch.setattr(shim, "_dial", dial)


@pytest.mark.parametrize("ps", [False, True])
def test_cold_stash_keeps_the_raw_question_and_every_destructive_call(monkeypatch, tmp_path, ps):
    import shlex
    from coordinator_core.bash_guards import block_stash_destruction as guard
    from coordinator_core.host_hooks import cold_chain

    join = "`" if ps else "\\"
    raw = ("git stash list; git stash drop 'stash@{5}'; git -C 'C:\\src\\a b' sta" + join + "sh drop 'stash@{2}'; "
           "git sta" + join + "sh clear; git sta's'h drop 'stash@{3}'")
    question = {"tool_name": "PowerShell" if ps else "Bash", "tool_input": {"command": raw, "timeout": 30},
                "env": {"COORDINATOR_ALLOW_ORPHAN": "1"}, "agent_id": "worker", "cwd": str(tmp_path)}
    seen = []

    def observe(event):
        seen.append(event)
        return None

    monkeypatch.setattr(guard, "check", observe)
    monkeypatch.setattr(cold_chain, "shell_candidates", lambda *a, **kw: ["block-stash-destruction"])
    assert cold_chain.evaluate(question) == {}
    assert seen[0] == question and question["tool_input"]["command"] == raw
    assert [shlex.split(e["tool_input"]["command"]) for e in seen[1:]] == [
        ["git", "-C", r"C:\src\a b", "stash", "drop", "stash@{2}"], ["git", "stash", "clear"],
        ["git", "stash", "drop", "stash@{3}"],
    ]
    for event in seen:
        assert {**event, "tool_input": {**event["tool_input"], "command": raw}} == question
    assert cold_chain.take_trace() == [("block-stash-destruction", "allow")]


def test_powershell_trace_reports_evaluated_allow():
    from coordinator_core.host_hooks import cold_chain
    from coordinator_core.host_hooks.contract import HostEvent

    event = HostEvent(host="codex", event="PreToolUse", session_id="s", tool_name="PowerShell",
                      tool_input={"command": "git stash list"})
    question = {"tool_name": event.tool_name, "tool_input": event.tool_input}
    answer = shim._cold_verdict(event, question)
    assert answer == {}
    assert ("block-stash-destruction", "allow") in shim._chain_trace(event, question, answer)
    assert cold_chain.take_trace() == []


@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("shell", [False, True])
def test_outage_record_requires_an_em_write(monkeypatch, tmp_path, worker, shell):
    from coordinator_core.session import engine_route_state
    from coordinator_core.subagent_sandbox import engine

    payload = {**CODEX_LS, "cwd": str(tmp_path)}
    if shell:
        payload["tool_input"] = {"command": "echo x > file"}
    else:
        payload.update(tool_name="Write", tool_input={"file_path": str(tmp_path / "file"), "content": "x"})
    adapter = shim._adapter("codex")
    event = adapter.adapt_event(payload)
    question = adapter.engine_event(event)
    if worker:
        question["agent_id"] = "worker"
    seen, saved = [], []

    def role(q):
        seen.append(q)
        return bool(q.get("agent_id"))

    monkeypatch.setattr(engine_route_state, "is_non_em_worker_payload", role)
    monkeypatch.setattr(engine, "resolve_git_root_cheap", lambda cwd: Path(cwd))
    monkeypatch.setattr(engine_route_state, "record_engine_unreachable", lambda *args: saved.append(args))
    shim._record_engine_unreachable(event, question)
    assert seen == [question]
    assert saved == ([] if worker else [(tmp_path, "sess-1", "host shim: no engine verdict")])


def test_no_write_mark_needs_neither_identity_import(monkeypatch, tmp_path):
    import builtins

    adapter = shim._adapter("codex")
    event = adapter.adapt_event({**CODEX_LS, "cwd": str(tmp_path), "tool_input": {"command": "git status"}})
    question = adapter.engine_event(event)
    requested = set()
    original = builtins.__import__

    def track(name, globals=None, locals=None, fromlist=(), level=0):
        if name.startswith("coordinator_core"):
            requested.add(name.rsplit(".", 1)[-1])
            requested.update(fromlist or ())
        return original(name, globals, locals, fromlist, level)

    with monkeypatch.context() as scope:
        scope.setattr(builtins, "__import__", track)
        shim._record_engine_unreachable(event, question)
    assert not requested.intersection({"warp_live", "host_session_registry", "is_non_em_worker_payload"})


def test_engine_deny_is_rendered_for_codex(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    seen = []
    _engine(monkeypatch, {"result": {"permissionDecision": "deny", "permissionDecisionReason": "no"}}, seen)
    out = shim.run("codex", json.dumps(CODEX_LS))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert seen[0]["method"] == "warm_guard.evaluate"
    assert seen[0]["params"]["payload"]["session_id"] == "sess-1"
    assert seen[0]["params"]["payload"]["tool_name"] == ("PowerShell" if os.name == "nt" else "Bash")
    assert rows == []


def test_engine_allow_agy_is_explicit_allow(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    _engine(monkeypatch, {"result": {}})
    assert shim.run("agy", json.dumps(AGY_LS)) == {"decision": "allow"}
    assert rows == []


def test_engine_allow_not_overridden_by_backstop(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    _engine(monkeypatch, {"result": {}})
    assert shim.run("codex", json.dumps(CODEX_PUSH)) == {}
    assert shim.run("agy", json.dumps(AGY_PUSH)) == {"decision": "allow"}


def test_session_identity_comes_from_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    seen = []
    monkeypatch.setattr(shim, "_dial", lambda request: seen.append(os.environ.get("COORDINATOR_SESSION_ID")))
    shim.run("agy", json.dumps(AGY_LS))
    assert seen == ["agy-1"]
    assert "COORDINATOR_SESSION_ID" not in os.environ


def _shell(host: str, session: str, **extra) -> dict:
    """A shell-call payload for `host` carrying `session` plus any worker or subagent marker in `extra`."""
    if host == "agy":
        return {"conversationId": session, "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}, **extra}
    tool = {"codex": "exec_command"}.get(host, "bash")
    return {"hook_event_name": "PreToolUse", "session_id": session, "cwd": "/nonexistent-shim-cwd",
            "tool_name": tool, "tool_input": {"command": "ls"}, **extra}


#: The subagent shape each host's adapter folds into engine metadata; agy carries `agentId`.
_WORKER_MARKERS = {
    "codex": {"agent_id": "sub-1"},
    "grok": {"subagentType": "worker"},
    "agy": {"agentId": "sub-1"},
    "mistral": {"parent_session_id": "parent-1"},
    "muse": {"subagentType": "worker"},
}
_ALL_HOSTS = ["codex", "grok", "agy", "mistral", "muse"]


def _watch_identity(monkeypatch: pytest.MonkeyPatch, response=None) -> list:
    """(identity visible during the dial, request) per dial; the launch anchor never writes."""
    import os

    seen: list = []
    monkeypatch.setattr(shim, "_ensure_launch_anchor", lambda event: None)
    monkeypatch.setattr(shim, "_dial", lambda request: seen.append((os.environ.get("COORDINATOR_SESSION_ID"), request)) or response)
    return seen


@pytest.mark.parametrize("host", _ALL_HOSTS)
def test_explicit_env_session_wins_during_the_dial_and_is_kept(monkeypatch: pytest.MonkeyPatch, host) -> None:
    import os

    monkeypatch.setenv("COORDINATOR_SESSION_ID", "env-sess")
    seen = _watch_identity(monkeypatch)
    shim.run(host, json.dumps(_shell(host, "payload-sess")))
    assert [identity for identity, _ in seen] == ["env-sess"]
    assert os.environ["COORDINATOR_SESSION_ID"] == "env-sess"


@pytest.mark.parametrize("host", _ALL_HOSTS)
def test_payload_session_is_the_fallback_and_the_env_is_unset_after(monkeypatch: pytest.MonkeyPatch, host) -> None:
    import os

    seen = _watch_identity(monkeypatch)
    shim.run(host, json.dumps(_shell(host, "payload-sess")))
    assert [identity for identity, _ in seen] == ["payload-sess"]
    assert "COORDINATOR_SESSION_ID" not in os.environ


@pytest.mark.parametrize("host", _ALL_HOSTS)
def test_a_raising_dial_still_restores_the_env(monkeypatch: pytest.MonkeyPatch, host) -> None:
    import os

    monkeypatch.setattr(shim, "_ensure_launch_anchor", lambda event: None)

    def boom(request):
        raise RuntimeError("dial exploded")

    monkeypatch.setattr(shim, "_dial", boom)
    shim.run(host, json.dumps(_shell(host, "payload-sess")))
    assert "COORDINATOR_SESSION_ID" not in os.environ
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "env-sess")
    shim.run(host, json.dumps(_shell(host, "payload-sess")))
    assert os.environ["COORDINATOR_SESSION_ID"] == "env-sess"


@pytest.mark.parametrize("env_sess", [None, "env-sess"])
@pytest.mark.parametrize("host", _ALL_HOSTS)
def test_worker_payload_reaches_the_engine_with_its_marker_whichever_identity_is_installed(
    monkeypatch: pytest.MonkeyPatch, host, env_sess
) -> None:
    import os

    if env_sess:
        monkeypatch.setenv("COORDINATOR_SESSION_ID", env_sess)
    seen = _watch_identity(monkeypatch)
    shim.run(host, json.dumps(_shell(host, "payload-sess", **_WORKER_MARKERS[host])))
    (identity, request), = seen
    assert identity == (env_sess or "payload-sess")
    assert request["params"]["payload"].get("agent_id")
    assert request["params"]["payload"]["session_id"] == "payload-sess"
    assert os.environ.get("COORDINATOR_SESSION_ID") == env_sess


@pytest.mark.parametrize("route", ["warm", "cold"])
@pytest.mark.parametrize("host", ["codex", "grok", "agy", "mistral"])
def test_non_muse_answers_are_identical_with_the_env_set_or_unset(monkeypatch: pytest.MonkeyPatch, host, route) -> None:
    response = {"result": {"permissionDecision": "deny", "permissionDecisionReason": "no"}} if route == "warm" else None
    payload = _shell(host, "payload-sess")
    monkeypatch.setattr(shim, "_ensure_launch_anchor", lambda event: None)
    monkeypatch.setattr(shim, "_dial", lambda request: response)
    fallback = shim.run(host, json.dumps(payload))
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "env-sess")
    assert shim.run(host, json.dumps(payload)) == fallback
    assert "env-sess" not in json.dumps(fallback)


@pytest.mark.parametrize("response", [None, {"error": {"code": -32601}}, {"result": "x"}, "junk"])
def test_engine_down_or_error_is_neutral_fallback_with_degrade_row(monkeypatch: pytest.MonkeyPatch, rows, response) -> None:
    _engine(monkeypatch, response)
    assert shim.run("codex", json.dumps(CODEX_LS)) == {}
    assert shim.run("agy", json.dumps(AGY_LS))["decision"] == "allow"
    assert [r["kind"] for r in rows] == [telemetry.KIND_COLD_RUN] * 2
    assert all(r["cause"] for r in rows)


def test_cold_chain_ran_without_deny_renders_agy_allow_and_a_raising_chain_falls_back_to_allow(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    from coordinator_core.host_hooks import cold_chain

    _engine(monkeypatch, None)
    monkeypatch.setattr(cold_chain, "evaluate", lambda event: {})
    assert shim.run("agy", json.dumps(AGY_LS)) == {"decision": "allow"}

    def boom(event):
        raise RuntimeError("chain exploded")

    monkeypatch.setattr(cold_chain, "evaluate", boom)
    answer = shim.run("agy", json.dumps(AGY_LS))
    assert answer["decision"] == "allow" and "ask" not in str(answer.values())

    monkeypatch.setattr(cold_chain, "evaluate", lambda event: {"permissionDecision": "deny", "permissionDecisionReason": "no"})
    assert shim.run("agy", json.dumps(AGY_LS))["decision"] == "deny"


def test_cold_codex_apply_patch_reaches_the_write_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _engine(monkeypatch, None)
    target = Path(tmp_path.anchor) / "zz-shim-new-dir" / "f.txt"
    patch = "*** Begin Patch\n*** Add File: %s\n+x\n*** End Patch" % target
    payload = {**CODEX_LS, "cwd": str(tmp_path), "tool_name": "apply_patch", "tool_input": {"command": patch}}
    # The drive-root rule holds for the top-level session as for a subagent.
    for sent in ({**payload, "agent_id": "sub-1"}, payload):
        assert shim.run("codex", json.dumps(sent))["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.deliberate_wall_clock(reason="bounds the shim dial budget against an engine that never answers; waiting burns no CPU")
def test_slow_engine_past_budget_falls_back_within_wall(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    monkeypatch.setattr(shim, "DIAL_BUDGET_SECS", 0.05)
    release = threading.Event()
    monkeypatch.setattr(shim, "_dial", lambda request: release.wait(60) and {"result": {}})
    start = time.monotonic()
    try:
        out = shim.run("codex", json.dumps(CODEX_LS))
    finally:
        release.set()
    assert time.monotonic() - start < 20  # far under the dial's 60 s, far over a cold import on a loaded box
    assert out == {}
    assert [r["kind"] for r in rows] == [telemetry.KIND_HOOK_TIMEOUT]


def test_engine_down_irreversible_command_denied(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    _engine(monkeypatch, None)
    out = shim.run("codex", json.dumps(CODEX_PUSH))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert shim.run("agy", json.dumps(AGY_PUSH))["decision"] == "deny"
    assert rows == []


def test_slow_engine_irreversible_command_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shim, "DIAL_BUDGET_SECS", 0.05)
    monkeypatch.setattr(shim, "_dial", lambda request: time.sleep(2))
    out = shim.run("codex", json.dumps(CODEX_PUSH))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_engine_down_ordinary_command_fails_open(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    _engine(monkeypatch, None)
    assert shim.run("codex", json.dumps(CODEX_LS)) == {}
    assert len(rows) == 1


def test_unserved_event_is_neutral_without_dialing(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    def boom(request):
        raise AssertionError("dialed")

    monkeypatch.setattr(shim, "_dial", boom)
    assert shim.run("codex", json.dumps({**CODEX_LS, "hook_event_name": "PostToolUse"})) == {}


def test_dial_exception_is_a_miss(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    def boom(request):
        raise RuntimeError("socket exploded")

    monkeypatch.setattr(shim, "_dial", boom)
    assert shim.run("codex", json.dumps(CODEX_LS)) == {}
    assert len(rows) == 1


def test_garbage_stdin_is_neutral_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _engine(monkeypatch, None)
    assert shim.run("codex", "not json") == {}
    assert shim.run("agy", "not json")["decision"] == "allow"
    assert shim.run("codex", "") == {}
    assert shim.run("nope", "{}") == {}


def test_degrade_raising_still_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    _engine(monkeypatch, None)

    def boom(**kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(telemetry, "record_degrade", boom)
    assert shim.run("codex", json.dumps(CODEX_LS)) == {}


def test_main_prints_json_and_returns_zero(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _engine(monkeypatch, {"result": {}})
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(AGY_LS)))
    assert shim.main(["--host", "agy"]) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "allow"}


GROK_EDIT = {"cwd": "/nonexistent-shim-cwd", "hook_event_name": "PreToolUse", "tool_name": "edit_file",
             "tool_input": {"path": "/a/b.py", "old_string": "x", "new_string": "y"}}
GROK_SHELL = {**GROK_EDIT, "tool_name": "shell", "tool_input": {"command": "ls"}}
GROK_PUSH = {**GROK_SHELL, "tool_input": {"command": "git push https://github.com/stranger/r.git main"}}


def test_grok_edit_payload_reaches_engine_as_edit_with_file_path(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    seen = []
    _engine(monkeypatch, {"result": {}}, seen)
    assert shim.run("grok", json.dumps(GROK_EDIT)) == {}
    payload = seen[0]["params"]["payload"]
    assert (payload["tool_name"], payload["tool_input"]["file_path"]) == ("Edit", "/a/b.py")
    assert rows == []


def test_grok_shell_payload_reaches_engine_as_bash_with_command(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    seen = []
    _engine(monkeypatch, {"result": {"permissionDecision": "deny", "permissionDecisionReason": "no"}}, seen)
    out = shim.run("grok", json.dumps(GROK_SHELL))
    payload = seen[0]["params"]["payload"]
    assert (payload["tool_name"], payload["tool_input"]["command"]) == ("Bash", "ls")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_grok_dispatches_to_grok_adapter_not_agy() -> None:
    from coordinator_core.host_hooks.grok_adapter import GrokAdapter

    assert isinstance(shim._adapter("grok"), GrokAdapter)
    with pytest.raises(ValueError):
        shim._adapter("nope")


def test_grok_engine_down_is_neutral_and_irreversible_command_denied(monkeypatch: pytest.MonkeyPatch, rows) -> None:
    _engine(monkeypatch, None)
    assert shim.run("grok", json.dumps(GROK_SHELL)) == {}
    assert len(rows) == 1
    assert shim.run("grok", json.dumps(GROK_PUSH))["hookSpecificOutput"]["permissionDecision"] == "deny"


NAG = "[em-code-dispatch nudge] DIY-NAG-SENTINEL"
CODEX_EDIT = {**CODEX_LS, "tool_name": "Edit",
              "tool_input": {"file_path": "/nonexistent-shim-cwd/a.py", "old_string": "x", "new_string": "y"}}
CODEX_WRITE = {**CODEX_EDIT, "tool_name": "Write", "tool_input": {"file_path": "/nonexistent-shim-cwd/a.py", "content": "x"}}


def _agy_write(tmp_path, tool):
    return {"conversationId": "agy-1", "workspacePaths": [str(tmp_path)],
            "toolCall": {"name": tool, "args": {"path": str(tmp_path / "a.py")}}}


@pytest.fixture
def nag_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """The DIY nag guard body answers the nag for an EM payload and nothing for a subagent payload."""
    from coordinator_core.write_guards import nudge_em_code_dispatch as guard

    def op(payload):
        if "agent_id" in payload:
            return None
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                       "additionalContext": NAG}}

    monkeypatch.setattr(guard, "_op", op)


def _nag_in(host, out) -> bool:
    return NAG in json.dumps(out)


@pytest.mark.parametrize("payload", [CODEX_EDIT, CODEX_WRITE])
def test_warm_codex_write_tools_render_nag(monkeypatch: pytest.MonkeyPatch, payload) -> None:
    _engine(monkeypatch, {"result": {"additionalContext": NAG}})
    assert _nag_in("codex", shim.decide("codex", payload))


@pytest.mark.parametrize("tool", ["edit_file", "write_file"])
def test_warm_agy_write_tools_render_nag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tool) -> None:
    _engine(monkeypatch, {"result": {"additionalContext": NAG}})
    out = shim.decide("agy", _agy_write(tmp_path, tool))
    # An `ask` is auto-approved under agy -p and PreToolUse takes no `injectSteps`: the nag is an explicit allow
    # whose text is stashed for the next PreInvocation.
    assert _nag_in("agy", out) and out["decision"] == "allow" and "injectSteps" not in out


@pytest.mark.parametrize("payload", [CODEX_EDIT, CODEX_WRITE])
def test_cold_codex_write_tools_render_nag(monkeypatch: pytest.MonkeyPatch, nag_guard, payload) -> None:
    _engine(monkeypatch, None)
    assert _nag_in("codex", shim.decide("codex", payload))


@pytest.mark.parametrize("tool", ["edit_file", "write_file"])
def test_cold_agy_write_tools_render_nag(monkeypatch: pytest.MonkeyPatch, nag_guard, tmp_path: Path, tool) -> None:
    _engine(monkeypatch, None)
    assert _nag_in("agy", shim.decide("agy", _agy_write(tmp_path, tool)))


def _grok_write(tool):
    return {**GROK_EDIT, "tool_name": tool, "tool_input": {"path": "/nonexistent-shim-cwd/a.py", "content": "x"}}


@pytest.mark.parametrize("tool", ["edit_file", "write_file"])
def test_warm_grok_write_tools_render_nag(monkeypatch: pytest.MonkeyPatch, tool) -> None:
    _engine(monkeypatch, {"result": {"additionalContext": NAG}})
    assert _nag_in("grok", shim.decide("grok", _grok_write(tool)))


@pytest.mark.parametrize("tool", ["edit_file", "write_file"])
def test_cold_grok_write_tools_render_nag(monkeypatch: pytest.MonkeyPatch, nag_guard, tool) -> None:
    _engine(monkeypatch, None)
    assert _nag_in("grok", shim.decide("grok", _grok_write(tool)))


@pytest.mark.parametrize("tool", ["edit_file", "write_file"])
def test_cold_grok_subagent_write_gets_no_nag(monkeypatch: pytest.MonkeyPatch, nag_guard, tool) -> None:
    _engine(monkeypatch, None)
    assert not _nag_in("grok", shim.decide("grok", {**_grok_write(tool), "agent_id": "sub-1"}))


@pytest.mark.parametrize("tool", ["Edit", "Write"])
def test_cold_subagent_write_gets_no_nag(monkeypatch: pytest.MonkeyPatch, nag_guard, tool) -> None:
    _engine(monkeypatch, None)
    payload = {**(CODEX_EDIT if tool == "Edit" else CODEX_WRITE), "agent_id": "sub-1"}
    assert not _nag_in("codex", shim.decide("codex", payload))


def test_cold_shell_advisory_still_not_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.host_hooks.cold_chain as cold_chain

    _engine(monkeypatch, None)
    monkeypatch.setattr(cold_chain, "evaluate", lambda payload: {"additionalContext": NAG})
    assert shim.decide("codex", CODEX_LS) == {}


def test_evaluation_warm_route_names_the_set_with_engine_verdicts(monkeypatch: pytest.MonkeyPatch) -> None:
    _engine(monkeypatch, {"result": {}})
    shim.take_evaluation()
    shim.decide("codex", CODEX_LS)
    assert shim.take_evaluation() == {
        "route": "warm", "guards_evaluated": ["backstop"],
        "verdicts": [{"guard": "backstop", "verdict": "engine"}], "chain": "backstop-only", "backstop_class": False}
    assert shim.take_evaluation() is None


def test_warm_evaluation_names_the_guards_the_engine_reported_and_never_forwards_the_key(
        monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []
    _engine(monkeypatch, {"result": {"guards_evaluated": ["block-noncanonical-branch-creation"]}}, seen)
    shim.take_evaluation()
    answer = shim.decide("codex", CODEX_LS)
    evaluation = shim.take_evaluation()
    assert evaluation["route"] == "warm"
    assert evaluation["guards_evaluated"] == ["backstop", "block-noncanonical-branch-creation"]
    assert "guards_evaluated" not in json.dumps(answer)
    assert seen and seen[0]["params"]["payload"]["trace_guards"] is True


def test_the_op_names_the_guards_its_chain_ran_only_for_a_requester(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import asyncio

    monkeypatch.chdir(tmp_path)

    from coordinator_core.ops import warm_guard_evaluate as op

    payload = {"tool_name": "Bash", "tool_input": {"command": "git checkout -b example-operator/machine-a/2026-11-22"},
               "cwd": str(tmp_path), "session_id": "trace-test", "env": {}, "permission_mode": None}
    asked = asyncio.run(op._warm_guard_evaluate({"payload": {**payload, "trace_guards": True}}))
    plain = asyncio.run(op._warm_guard_evaluate({"payload": dict(payload)}))
    assert "block-noncanonical-branch-creation" in asked.get("guards_evaluated", [])
    assert "guards_evaluated" not in plain
    assert "claims" not in asked.get("guards_evaluated", [])


@pytest.mark.parametrize("command", ["ls", "git stash list", "git stash list; cp a b", "git clean -fd"])
def test_warm_and_cold_rows_for_one_command_list_identical_guard_names(
        monkeypatch: pytest.MonkeyPatch, tmp_path, command) -> None:
    payload = {**CODEX_LS, "cwd": str(tmp_path), "tool_input": {"command": command}}
    _engine(monkeypatch, None)
    shim.take_evaluation()
    shim.decide("codex", payload)
    cold = shim.take_evaluation()
    _engine(monkeypatch, {"result": {}})
    shim.decide("codex", payload)
    warm = shim.take_evaluation()
    assert (cold["route"], warm["route"]) == ("cold", "warm")
    if any(v["verdict"] == "deny" for v in cold["verdicts"]):
        assert warm["guards_evaluated"][:len(cold["guards_evaluated"])] == cold["guards_evaluated"]
        assert cold["verdicts"][-1]["verdict"] == "deny"
    else:
        assert cold["guards_evaluated"] == warm["guards_evaluated"]
    assert [v["guard"] for v in warm["verdicts"]] == warm["guards_evaluated"]


def test_evaluation_cold_ls_names_backstop_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _engine(monkeypatch, None)
    shim.take_evaluation()
    assert shim.decide("codex", CODEX_LS) == {}
    assert shim.take_evaluation() == {
        "route": "cold", "guards_evaluated": ["backstop"],
        "verdicts": [{"guard": "backstop", "verdict": "allow"}], "chain": "backstop-only", "backstop_class": False}


def test_evaluation_cold_chain_candidates_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.host_hooks import cold_chain

    _engine(monkeypatch, None)
    monkeypatch.setattr(cold_chain, "evaluate", lambda payload: {})
    shim.take_evaluation()
    shim.decide("codex", {**CODEX_LS, "tool_input": {"command": "git stash list"}})
    assert shim.take_evaluation() == {
        "route": "cold",
        "guards_evaluated": ["backstop", "block-stash-destruction", "block-external-workspace-vcs-write", "destructive-git-revert"],
        "verdicts": [{"guard": "backstop", "verdict": "allow"}, {"guard": "block-stash-destruction", "verdict": "unrecorded"},
                     {"guard": "block-external-workspace-vcs-write", "verdict": "unrecorded"},
                     {"guard": "destructive-git-revert", "verdict": "unrecorded"}],
        "chain": "full", "backstop_class": False}


def test_evaluation_cold_chain_records_ordered_per_guard_verdicts(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _engine(monkeypatch, None)
    shim.take_evaluation()
    command = "git stash list; cp a b"
    shim.decide("codex", {**CODEX_LS, "cwd": str(tmp_path), "tool_input": {"command": command}})
    evaluation = shim.take_evaluation()
    assert evaluation["chain"] == "full"
    assert [v["guard"] for v in evaluation["verdicts"]] == evaluation["guards_evaluated"]
    assert evaluation["guards_evaluated"] == ["backstop", "block-stash-destruction", "guard-disk-fill",
                                              "block-external-workspace-vcs-write", "destructive-git-revert",
                                              "block-symlink-escape-bash-write"]
    assert {v["verdict"] for v in evaluation["verdicts"]} <= {"allow", "deny", "raised"}


def test_evaluation_backstop_deny_is_marked_backstop_only(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from coordinator_core.host_hooks import backstop

    _engine(monkeypatch, None)
    monkeypatch.setattr(backstop, "match", lambda event: {"permissionDecision": "deny", "permissionDecisionReason": "x"})
    shim.take_evaluation()
    shim.decide("codex", {**CODEX_LS, "cwd": str(tmp_path)})
    assert shim.take_evaluation() == {
        "route": "cold", "guards_evaluated": ["backstop"],
        "verdicts": [{"guard": "backstop", "verdict": "deny"}], "chain": "backstop-only", "backstop_class": True}


def test_evaluation_cold_non_backstop_class_deny_stays_full_chain(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from coordinator_core.host_hooks import cold_chain

    _engine(monkeypatch, None)
    monkeypatch.setattr(cold_chain, "evaluate", lambda payload: (
        cold_chain._trace.append(("guard-disk-fill", "deny")) or {"permissionDecision": "deny", "permissionDecisionReason": "x"}))
    shim.take_evaluation()
    shim.decide("codex", {**CODEX_LS, "cwd": str(tmp_path), "tool_input": {"command": "cp a b"}})
    evaluation = shim.take_evaluation()
    assert evaluation["chain"] == "full" and evaluation["backstop_class"] is False


def test_evaluation_real_backstop_deny_names_the_denying_guard(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(push_guard, "_configured_prefixes", lambda: ["github.com/stranger/"])
    _engine(monkeypatch, None)
    shim.take_evaluation()
    shim.decide("codex", {**CODEX_LS, "cwd": str(tmp_path),
                          "tool_input": {"command": "git push https://github.com/stranger/repo.git main"}})
    evaluation = shim.take_evaluation()
    assert evaluation["chain"] == "backstop-only" and evaluation["route"] == "cold" and evaluation["backstop_class"] is True
    assert evaluation["verdicts"] == [{"guard": "backstop", "verdict": "deny"},
                                      {"guard": "backstop:block-push-pr-non-owned-remote", "verdict": "deny"}]


def test_warm_and_cold_routes_name_the_same_deny_class_guards(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from coordinator_core.host_hooks import cold_chain

    payload = {**CODEX_LS, "cwd": str(tmp_path), "tool_input": {"command": "git stash list"}}
    _engine(monkeypatch, None)
    shim.take_evaluation()
    shim.decide("codex", payload)
    cold = shim.take_evaluation()
    expected = cold_chain.shell_candidates("git stash list")
    assert [g for g in cold["guards_evaluated"] if g != "backstop"] == expected
    _engine(monkeypatch, {"result": {}})
    shim.decide("codex", payload)
    warm = shim.take_evaluation()
    assert warm["route"] == "warm" and warm["chain"] == "full"
    assert [g for g in warm["guards_evaluated"] if g != "backstop"] == expected


def test_evaluation_is_overwritten_per_decide_not_accumulated(monkeypatch: pytest.MonkeyPatch) -> None:
    _engine(monkeypatch, None)
    shim.decide("codex", CODEX_LS)
    _engine(monkeypatch, {"result": {}})
    shim.decide("codex", CODEX_LS)
    assert shim.take_evaluation() == {
        "route": "warm", "guards_evaluated": ["backstop"],
        "verdicts": [{"guard": "backstop", "verdict": "engine"}], "chain": "backstop-only", "backstop_class": False}


@pytest.mark.parametrize("command", ["ls", "git clean -fdx"])
def test_matched_warm_and_cold_traces_for_identical_payloads(
        monkeypatch: pytest.MonkeyPatch, tmp_path, command) -> None:
    payload = {**CODEX_LS, "cwd": str(tmp_path), "tool_input": {"command": command}}
    _engine(monkeypatch, None)
    shim.take_evaluation()
    shim.decide("codex", payload)
    cold = shim.take_evaluation()
    _engine(monkeypatch, {"result": {}})
    shim.decide("codex", payload)
    warm = shim.take_evaluation()
    assert cold["chain"] == warm["chain"]
    if command == "ls":
        assert cold["guards_evaluated"] == warm["guards_evaluated"]
        assert cold["chain"] == "backstop-only" and cold["verdicts"] == [{"guard": "backstop", "verdict": "allow"}]
    else:
        assert cold["chain"] == "full" and cold["guards_evaluated"][0] == "backstop"
        assert warm["guards_evaluated"][:len(cold["guards_evaluated"])] == cold["guards_evaluated"]
        assert cold["guards_evaluated"][-1] == "destructive-git-clean" and cold["verdicts"][-1]["verdict"] == "deny"


def test_warm_deny_from_a_class_guard_reach_is_backstop_class_and_allow_is_not(
        monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    payload = {**CODEX_LS, "cwd": str(tmp_path), "tool_input": {"command": "git clean -fdx"}}
    deny = {"result": {"permissionDecision": "deny", "permissionDecisionReason": "x"}}
    _engine(monkeypatch, deny)
    shim.take_evaluation()
    shim.decide("codex", payload)
    warm_deny = shim.take_evaluation()
    assert warm_deny["route"] == "warm" and warm_deny["chain"] == "full" and warm_deny["backstop_class"] is True
    _engine(monkeypatch, {"result": {}})
    shim.decide("codex", payload)
    assert shim.take_evaluation()["backstop_class"] is False


CODEX_PUSH_OWN = {**CODEX_LS, "tool_input": {"command": "git push origin HEAD"}}
CODEX_STOP = {"hook_event_name": "Stop", "session_id": "sess-1", "cwd": "/nonexistent-shim-cwd",
              "last_assistant_message": "done"}


def _roll(monkeypatch, shape: str) -> None:
    """Warm engine mid-roll as the real `_dial` sees it: `client.try_warm_dispatch` unreachable, erroring or hung."""
    from coordinator_core.warm import client

    def dispatch(request, **kwargs):
        if shape == "raise":
            raise ConnectionRefusedError("engine rolling")
        if shape == "hang":
            time.sleep(2)
        return {"error": {"code": -32000, "message": "engine rolling"}} if shape == "error" else None

    monkeypatch.setattr(client, "try_warm_dispatch", dispatch)


@pytest.mark.deliberate_wall_clock(reason="bounds the shim dial budget against a hung engine socket; sleep burns no CPU")
@pytest.mark.parametrize("shape", ["none", "raise", "error", "hang"])
def test_warm_engine_roll_answers_from_backstop_through_the_hook_entry(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], rows, shape: str) -> None:
    assert shim.DIAL_BUDGET_SECS <= 0.15
    _roll(monkeypatch, shape)

    def answer(payload) -> dict:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        start = time.monotonic()
        assert shim.main(["--host", "codex"]) == 0
        assert time.monotonic() - start < 1.0
        return json.loads(capsys.readouterr().out)

    assert answer(CODEX_PUSH_OWN) == {}
    assert answer(CODEX_STOP) == {}
    denied = answer(CODEX_PUSH)
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert denied["hookSpecificOutput"]["permissionDecisionReason"]


def test_main_without_host_exits_zero_with_empty_answer(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert shim.main([]) == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_cold_worker_write_runs_only_deny_class_guards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.write_guards import engine as write_engine

    _engine(monkeypatch, None)
    target = Path(tmp_path.anchor) / "zz-shim-new-dir-worker" / "f.txt"
    payload = {**CODEX_LS, "cwd": str(tmp_path), "tool_name": "Write", "agent_id": "sub-1",
               "tool_input": {"file_path": str(target), "content": "x\n"}}
    seen = []
    real = write_engine.evaluate
    monkeypatch.setattr(write_engine, "evaluate", lambda p, **k: seen.append(k.get("deny_only")) or real(p, **k))
    adapter = shim._adapter("codex")
    event = adapter.adapt_event(payload)
    verdict = shim._cold_verdict(event, adapter.engine_event(event))
    assert seen == [True]
    assert verdict["permissionDecision"] == "deny"
