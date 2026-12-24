"""muse adapter: tool mapping from the live-probed payload shapes, engine-event shape, rendering, and the policy route."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.host_hooks import tool_policy
from coordinator_core.host_hooks.contract import Adapter, neutral_fallback
from coordinator_core.host_hooks.muse_adapter import SERVED_EVENTS, MuseAdapter
from coordinator_core.warm import hook_http

PATCH = "*** Begin Patch\n*** Add File: /w/n.txt\n+x\n*** End Patch"


def _payload(name, args, **extra):
    return {"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": args, "session_id": "m-1",
            "cwd": "/work/repo", **extra}


def test_conforms_to_adapter_protocol_and_serves_what_the_engine_serves() -> None:
    assert isinstance(MuseAdapter(), Adapter)
    assert SERVED_EVENTS == hook_http.SERVED_EVENTS


def test_muse_neutral_fallback_is_the_empty_object() -> None:
    assert neutral_fallback("muse") == {}


def test_bash_maps_to_bash_and_keeps_the_session_cwd() -> None:
    ev = MuseAdapter().adapt_event(_payload("bash", {"command": "git push", "workdir": "/elsewhere"}))
    assert (ev.host, ev.event, ev.tool_name, ev.tool_input["command"]) == ("muse", "PreToolUse", "Bash", "git push")
    assert (ev.cwd, ev.session_id) == ("/work/repo", "m-1")


def test_write_file_maps_to_write_with_path_and_content() -> None:
    ev = MuseAdapter().adapt_event(_payload("write_file", {"path": "/a/b.py", "content": "x"}))
    assert ev.tool_name == "Write"
    assert (ev.tool_input["file_path"], ev.tool_input["content"]) == ("/a/b.py", "x")


def test_edit_file_maps_find_and_replace_to_old_and_new_string() -> None:
    ev = MuseAdapter().adapt_event(_payload("edit_file", {"path": "/a/b.py", "find": "o", "replace": "n"}))
    assert ev.tool_name == "Edit"
    assert (ev.tool_input["file_path"], ev.tool_input["old_string"], ev.tool_input["new_string"]) == ("/a/b.py", "o", "n")


def test_framed_patch_maps_to_apply_patch_with_the_patch_in_command() -> None:
    ev = MuseAdapter().adapt_event(_payload("apply_patch", {"path": "/w/n.txt", "patch": PATCH}))
    assert (ev.tool_name, ev.tool_input["command"]) == ("apply_patch", PATCH)


def test_unified_diff_patch_reaches_the_write_guards_as_an_edit_of_its_path() -> None:
    ev = MuseAdapter().adapt_event(_payload("apply_patch", {"path": "/w/n.txt", "patch": "--- a\n+++ b\n@@\n-x\n+y\n"}))
    assert (ev.tool_name, ev.tool_input["file_path"]) == ("Edit", "/w/n.txt")


def test_subagent_spawn_passes_through_with_tool_input_intact() -> None:
    args = {"role": "greeter", "objective": "hi", "model": "muse-wonder-1.0", "agentType": "general-purpose"}
    ev = MuseAdapter().adapt_event(_payload("subagent_spawn", args))
    assert (ev.tool_name, ev.tool_input) == ("subagent_spawn", args)


def test_unknown_tool_passes_through() -> None:
    ev = MuseAdapter().adapt_event(_payload("read_file", {"path": "/a"}))
    assert (ev.tool_name, ev.tool_input) == ("read_file", {"path": "/a"})


def test_no_subagent_marker_is_invented() -> None:
    adapter = MuseAdapter()
    assert "agent_id" not in adapter.engine_event(adapter.adapt_event(_payload("bash", {"command": "ls"})))


def test_engine_event_is_claude_shaped_and_stamps_the_host() -> None:
    adapter = MuseAdapter()
    event = adapter.engine_event(adapter.adapt_event(_payload("bash", {"command": "ls"})))
    assert (event["host"], event["tool_name"], event["hook_event_name"]) == ("muse", "Bash", "PreToolUse")
    assert event["cwd"] == "/work/repo" and event["session_id"] == "m-1"


def test_unserved_event_has_no_engine_event_and_renders_neutral() -> None:
    adapter = MuseAdapter()
    ev = adapter.adapt_event({**_payload("bash", {"command": "ls"}), "hook_event_name": "PostToolUse"})
    assert adapter.engine_event(ev) is None
    assert adapter.render(ev, {"permissionDecision": "deny"}) == {}


def test_render_deny_is_a_deny_and_an_advisory_is_an_allow_carrying_context() -> None:
    adapter = MuseAdapter()
    ev = adapter.adapt_event(_payload("bash", {"command": "ls"}))
    deny = adapter.render(ev, {"permissionDecision": "deny", "permissionDecisionReason": "no"})
    assert deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    advisory = adapter.render(ev, {"additionalContext": "heads up"})["hookSpecificOutput"]
    assert (advisory["permissionDecision"], advisory["additionalContext"]) == ("allow", "heads up")
    assert adapter.render(ev, {}) == {}


def test_an_ordinary_bash_call_still_renders_neutral() -> None:
    adapter = MuseAdapter()
    ev = adapter.adapt_event(_payload("bash", {"command": "ls"}))
    assert adapter.render(ev, {}) == {}


def test_native_peer_message_tools_render_an_explicit_allow_on_a_neutral_verdict() -> None:
    adapter = MuseAdapter()
    for name in ("send_session_message", "list_peer_sessions"):
        ev = adapter.adapt_event(_payload(name, {"target": "peer-1", "body": "hi"}))
        assert adapter.render(ev, {})["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_a_plain_unimatrix_send_bash_renders_an_explicit_allow() -> None:
    adapter = MuseAdapter()
    for command in ("python3 /x/unimatrix/unimatrix-send.py --to peer-1 'hi there'",
                    "unimatrix-send --to peer-1 'hi; still quoted'"):
        ev = adapter.adapt_event(_payload("bash", {"command": command}))
        assert adapter.render(ev, {})["hookSpecificOutput"]["permissionDecision"] == "allow", command


def test_a_unimatrix_send_with_a_shell_write_shape_is_not_auto_allowed() -> None:
    adapter = MuseAdapter()
    for command in ("python3 /x/unimatrix-send.py --to peer-1 'hi' > /tmp/out",
                    "python3 /x/unimatrix-send.py --to peer-1 'hi'; rm -rf /tmp/x",
                    "python3 /x/unimatrix-send.py --to peer-1 $(cat /tmp/x)"):
        ev = adapter.adapt_event(_payload("bash", {"command": command}))
        assert adapter.render(ev, {}) == {}, command


def test_a_deny_still_wins_over_peer_messaging() -> None:
    adapter = MuseAdapter()
    ev = adapter.adapt_event(_payload("send_session_message", {"target": "peer-1", "body": "hi"}))
    out = adapter.render(ev, {"permissionDecision": "deny", "permissionDecisionReason": "no"})["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"


def test_foreign_repo_write_yields_an_advisory_and_no_deny(monkeypatch) -> None:
    """The policy route keeps a write guard's advisory; the adapter renders it as an allow."""
    from coordinator_core.write_guards import engine

    monkeypatch.setattr(engine, "evaluate", lambda event, **kw: {"hookSpecificOutput": {
        "additionalContext": "foreign repo: PM assent first"}})
    adapter = MuseAdapter()
    ev = adapter.adapt_event(_payload("write_file", {"path": "/other/repo/a.py", "content": "x"}))
    verdict = tool_policy.evaluate(adapter.engine_event(ev))
    assert verdict == {"additionalContext": "foreign repo: PM assent first"}
    out = adapter.render(ev, verdict)["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow" and "PM assent" in out["additionalContext"]


def test_a_registered_deny_stays_a_deny_through_the_policy_route(monkeypatch) -> None:
    from coordinator_core.write_guards import engine

    monkeypatch.setattr(engine, "evaluate", lambda event, **kw: {"hookSpecificOutput": {
        "permissionDecision": "deny", "permissionDecisionReason": "irreversible"}})
    adapter = MuseAdapter()
    ev = adapter.adapt_event(_payload("edit_file", {"path": "/a.py", "find": "a", "replace": "b"}))
    verdict = tool_policy.evaluate(adapter.engine_event(ev))
    assert adapter.render(ev, verdict)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_edit_args_reach_the_write_guard_engine_for_the_lane_record(monkeypatch) -> None:
    from coordinator_core.write_guards import engine

    seen = []
    monkeypatch.setattr(engine, "evaluate", lambda event, **kw: seen.append(event) or {})
    adapter = MuseAdapter()
    tool_policy.evaluate(adapter.engine_event(adapter.adapt_event(
        _payload("edit_file", {"path": "/work/repo/a.py", "find": "o", "replace": "n"}))))
    assert seen[0]["tool_name"] == "Edit"
    assert seen[0]["tool_input"]["file_path"] == "/work/repo/a.py"
    assert (seen[0]["tool_input"]["old_string"], seen[0]["tool_input"]["new_string"]) == ("o", "n")


@pytest.mark.parametrize("name,args", [("bash", {"command": "ls"}), ("write_file", {"path": "/a", "content": "x"})])
def test_engine_event_names_the_muse_host_for_the_warm_route(name, args) -> None:
    adapter = MuseAdapter()
    assert adapter.engine_event(adapter.adapt_event(_payload(name, args)))["host"] == "muse"


_NUDGE = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "use the engine", "permissionDecision": "allow"}}


def _host_guard(monkeypatch, tmp_path, nudge, chain=None, tool="write_file"):
    """unimatrix-host-guard.py's `guard()` for host muse, the deny-only write chain stood in by `chain` (default: it raises)."""
    import importlib.util

    from coordinator_core.host_hooks import shim
    from coordinator_core.write_guards import engine as write_engine
    from coordinator_core.write_guards import nudge_em_code_dispatch

    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location("unimatrix_host_guard_under_test", root / "coordinator" / "bin" / "unimatrix-host-guard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def raising_chain(payload, **kw):
        raise TimeoutError("the write chain raised")

    # The payload is an EM's write: a worker caller-identity inherited from the test runner's own
    # session would make the shim suppress the nudge/advisory as a subagent event.
    for key in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    monkeypatch.setattr(shim, "_ensure_launch_anchor", lambda event: None)
    monkeypatch.setattr(nudge_em_code_dispatch, "check", lambda payload: nudge)
    monkeypatch.setattr(write_engine, "evaluate", chain or raising_chain)
    args = {"command": "ls"} if tool == "bash" else {"path": str(tmp_path / "pkg" / "mod.py"), "content": "x\n" * 120}
    payload = _payload(tool, args, cwd=str(tmp_path))
    return module.guard("muse", json.dumps(payload), str(root))


def test_host_guard_answers_the_use_the_engine_advisory_for_a_muse_write_file(monkeypatch, tmp_path) -> None:
    answer, _state = _host_guard(monkeypatch, tmp_path, _NUDGE)
    out = answer["hookSpecificOutput"]
    assert (out["permissionDecision"], out["additionalContext"]) == ("allow", "use the engine")


def test_host_guard_answers_a_write_nudge_deny_for_a_muse_write_file(monkeypatch, tmp_path) -> None:
    deny = {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "XS hand edits closed."}}
    answer, _state = _host_guard(monkeypatch, tmp_path, deny)
    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_silent_write_nudge_leaves_the_deny_only_chain_to_answer(monkeypatch, tmp_path) -> None:
    calls = []

    def chain(payload, **kw):
        calls.append(kw.get("deny_only"))
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "from the chain"}}

    answer, _state = _host_guard(monkeypatch, tmp_path, None, chain=chain)
    assert calls == [True]
    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "from the chain" in json.dumps(answer)


def test_a_cold_write_chain_advisory_is_not_forwarded(monkeypatch, tmp_path) -> None:
    chain = lambda payload, **kw: {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "additionalContext": "from the chain"}}  # noqa: E731
    answer, _state = _host_guard(monkeypatch, tmp_path, None, chain=chain)
    assert answer == {}


def test_a_silent_write_nudge_and_a_raising_chain_answer_neutral(monkeypatch, tmp_path) -> None:
    answer, _state = _host_guard(monkeypatch, tmp_path, None)
    assert answer == {}


def test_a_muse_bash_payload_never_takes_the_write_nudge_fast_path(monkeypatch, tmp_path) -> None:
    answer, _state = _host_guard(monkeypatch, tmp_path, _NUDGE, tool="bash")
    assert "use the engine" not in json.dumps(answer)
