
from __future__ import annotations

import json

from coordinator_core.warm import hook_http


def test_routing_is_per_registration_not_per_event():
    assert hook_http.op_for_path("/hook/session.boot_sweep") == "session.boot_sweep"
    assert hook_http.op_for_path("/hook/hooks.track_dispatched_agents") == "hooks.track_dispatched_agents"
    assert (
        hook_http.op_for_path("/hook/hooks.track_dispatched_agents")
        != hook_http.op_for_path("/hook/session.boot_sweep")
    )


def test_bare_hook_path_still_routes_to_the_guard_op():
    assert hook_http.op_for_path("/hook") == hook_http.DEFAULT_OP_NAME
    assert hook_http.op_for_path("/hook/") == hook_http.DEFAULT_OP_NAME


def test_unroutable_paths_are_refused_rather_than_dispatched():
    for path in ("/hook/ceremony.scoped_git_commit", "/hook/../etc", "/hook/hooks.a/b", "/hooks", "/hook/"[:5] + "x"):
        assert hook_http.op_for_path(path) is None


def test_per_event_fields_reach_the_op():
    payload = hook_http.payload_from_event(
        {
            "hook_event_name": "UserPromptExpansion",
            "prompt": "the operator's text",
            "source": "startup",
            "tool_response": {"ok": True},
            "trigger": "auto",
            "agent_type": "executor",
        }
    )
    assert payload["prompt"] == "the operator's text"
    assert payload["source"] == "startup"
    assert payload["tool_response"] == {"ok": True}
    assert payload["trigger"] == "auto"
    assert payload["agent_type"] == "executor"


def test_env_is_still_the_only_narrowed_key():
    payload = hook_http.payload_from_event(
        {"hook_event_name": "PreToolUse", "env": {"COORDINATOR_ALLOW_X": "1", "AWS_SECRET_ACCESS_KEY": "leak"}}
    )
    assert payload["env"] == {"COORDINATOR_ALLOW_X": "1"}
    assert "AWS_SECRET_ACCESS_KEY" not in json.dumps(payload)


def test_injected_content_survives_the_success_path():
    frame = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"additionalContext": "ctx for the model", "systemMessage": "for the operator"}}
    ).encode("utf-8")
    body = hook_http.interpret_result("UserPromptExpansion", frame)
    assert body["hookSpecificOutput"]["additionalContext"] == "ctx for the model"
    assert body["systemMessage"] == "for the operator"
    assert body["hookSpecificOutput"]["hookEventName"] == "UserPromptExpansion"


def test_success_path_still_refuses_to_fabricate_an_allow():
    frame = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"additionalContext": "ctx", "permissionDecision": "allow"}}
    ).encode("utf-8")
    body = hook_http.interpret_result("PreToolUse", frame)
    assert "permissionDecision" not in body["hookSpecificOutput"]
    assert "permissionDecision" not in json.dumps(body)


def test_a_deny_is_unaffected_by_the_passthrough():
    frame = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"permissionDecision": "deny", "permissionDecisionReason": "scoped pathspec missing"}}
    ).encode("utf-8")
    body = hook_http.interpret_result("PreToolUse", frame)
    assert body["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert body["hookSpecificOutput"]["permissionDecisionReason"] == "scoped pathspec missing"


def test_an_error_envelope_is_still_not_a_verdict():
    """METHOD_NOT_FOUND for an op a clone predates must stay a loud did-not-run, not an
    injection-shaped success with empty content."""
    frame = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32601}}).encode("utf-8")
    body = hook_http.interpret_result("SessionStart", frame)
    assert "did not run" in body["hookSpecificOutput"]["additionalContext"]
    assert "guard did not run" in body["systemMessage"]


def test_bare_hook_still_refuses_an_event_it_has_no_route_for():
    assert hook_http.route_for_event("PreToolUse") == hook_http.DEFAULT_OP_NAME
    assert hook_http.route_for_event("SessionStart") is None

    body = hook_http.unserved_response("SessionStart")
    assert "did not run" in body["hookSpecificOutput"]["additionalContext"]
    assert "permissionDecision" not in json.dumps(body)

    assert hook_http.op_for_path("/hook/session.boot_sweep") == "session.boot_sweep"


def _ctx(body):
    return body.get("hookSpecificOutput", {}).get("additionalContext")


def test_additional_context_is_nested_where_the_harness_reads_it():
    """MEASURED against harness 2.1.245 (agent-klabauter-0e): the top-level key is IGNORED
    and the nested one is honoured, discriminated by sending each shape alone. A top-level
    copy is not a harmless duplicate -- it is the injection silently going nowhere."""
    frame = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"additionalContext": "sentinel"}}).encode("utf-8")
    body = hook_http.interpret_result("UserPromptSubmit", frame)
    assert _ctx(body) == "sentinel"
    assert "additionalContext" not in body


def test_an_op_that_already_nests_keeps_its_own_value():
    frame = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"additionalContext": "top", "hookSpecificOutput": {"additionalContext": "nested"}}}
    ).encode("utf-8")
    assert _ctx(hook_http.interpret_result("UserPromptSubmit", frame)) == "nested"


def test_the_did_not_run_warning_actually_reaches_the_model():
    for body in (
        hook_http.unreachable_response("PreToolUse", "listener down"),
        hook_http.unserved_response("SessionStart"),
    ):
        assert "did not run" in _ctx(body)
        assert "additionalContext" not in body
        assert body["systemMessage"]


def test_system_message_and_suppress_output_stay_top_level():
    frame = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"systemMessage": "for the operator", "suppressOutput": True}}
    ).encode("utf-8")
    body = hook_http.interpret_result("Stop", frame)
    assert body["systemMessage"] == "for the operator"
    assert body["suppressOutput"] is True


# --- Events the harness refuses a `hookSpecificOutput` wrapper for -----------------------
#
# `hookEventName` is validated against a closed enum that does not contain every event the
# harness DIALS. `SessionEnd` dials, routes, runs the op -- and the response then fails
# validation on the echoed name, taking the op's `additionalContext` with it. Measured by
# coordinator-content-repo-cd on harness 2.1.258 (two-arm paired control, one field different). These
# tests pin the shape, not the enum: see `EVENTS_REJECTING_HOOK_SPECIFIC_OUTPUT`'s own
# negative spec for why the set is a list of measurements rather than a copy of the enum.


def test_sessionend_responses_omit_the_wrapper_the_harness_rejects():
    for body in (
        hook_http.allow_response("SessionEnd"),
        hook_http.unreachable_response("SessionEnd", "engine down"),
        hook_http.unserved_response("SessionEnd"),
    ):
        assert "hookSpecificOutput" not in body


def test_a_served_event_still_carries_the_wrapper_and_its_event_name():
    body = hook_http.allow_response("PostToolUse")
    assert body["hookSpecificOutput"]["hookEventName"] == "PostToolUse"


def test_sessionend_response_carries_no_context_key_at_all():
    for result in ({"additionalContext": "ctx"}, {"hookSpecificOutput": {"additionalContext": "ctx"}}):
        body = hook_http.allow_response("SessionEnd", result)
        assert "additionalContext" not in body
        assert "hookSpecificOutput" not in body


def test_a_deny_on_a_wrapper_refusing_event_reports_unrun_never_a_bare_deny():
    """The worst-direction failure this module exists to prevent, closed in code.

    `deny_response` bypasses `_envelope` because a deny IS the nested keys. On an event the
    harness refuses a wrapper for, emitting them fails validation -- and the harness fails
    open on a response it cannot read, so the one path whose whole job is to BLOCK would
    become a silent no-op exactly when it fires.

    Unreachable today: `BLOCKING_EVENTS` is `PreToolUse` alone and no op on a wrapper-
    refusing event emits a deny. It was documented as unreachable and not enforced, which is
    the same shape as a guard that reads correct and attests nothing. Mutation check: delete
    the `EVENTS_REJECTING_HOOK_SPECIFIC_OUTPUT` check in `_decision_to_response` and this
    fails with a `hookSpecificOutput` carrying `permissionDecision: deny`.
    """
    body = hook_http._decision_to_response(
        "SessionEnd", {"permissionDecision": "deny", "permissionDecisionReason": "nope"}
    )
    assert "hookSpecificOutput" not in body
    assert body.get("permissionDecision") is None
    assert "did not run" in body["systemMessage"]


def test_a_deny_on_a_normal_blocking_event_is_untouched():
    body = hook_http._decision_to_response(
        "PreToolUse", {"permissionDecision": "deny", "permissionDecisionReason": "nope"}
    )
    assert body["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert body["hookSpecificOutput"]["permissionDecisionReason"] == "nope"


def test_unserved_stop_family_never_feeds_context_back_to_the_model():
    """Stop's additionalContext re-enters as a new turn, whose end fires Stop again: an
    unserved Stop carrying a notice loops until the harness's block cap trips."""
    for event in ("Stop", "SubagentStop"):
        body = hook_http.unserved_response(event)
        assert _ctx(body) is None
        assert "additionalContext" not in json.dumps(body)
        assert "decision" not in body
        assert body["systemMessage"]


_ROUTING_KEY_ERROR = (
    "Missing required routing key: op hooks.x scope=common_dir requires _origin_worktree"
)


def _use_settings_home(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path / "state" / "door-fail-open.log"


def _assert_no_loop(body):
    assert "additionalContext" not in json.dumps(body)
    assert "decision" not in body
    assert "guard did not run" in body["systemMessage"]


def test_unreachable_response_on_a_continuation_event_never_feeds_context(monkeypatch, tmp_path):
    _use_settings_home(monkeypatch, tmp_path)
    for event in ("Stop", "SubagentStop"):
        _assert_no_loop(hook_http.unreachable_response(event, "listener down"))
    body = hook_http.unreachable_response("PostToolUse", "listener down")
    assert "did not run" in _ctx(body)


def test_a_jsonrpc_routing_key_error_on_stop_is_plain_and_logged_whole(monkeypatch, tmp_path):
    log = _use_settings_home(monkeypatch, tmp_path)
    frame = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": _ROUTING_KEY_ERROR}}
    ).encode("utf-8")
    for event in ("Stop", "SubagentStop"):
        body = hook_http.interpret_result(event, frame)
        _assert_no_loop(body)
        assert "not inside a git project" in body["systemMessage"]
        assert str(log) in body["systemMessage"]
        for leaked in ("routing key", "_origin_worktree"):
            assert leaked not in body["systemMessage"]
    assert _ROUTING_KEY_ERROR in log.read_text()
    context = _ctx(hook_http.interpret_result("PostToolUse", frame))
    assert "routing key" not in context and "_origin_worktree" not in context


def test_evaluate_cold_failure_on_stop_never_feeds_context(monkeypatch, tmp_path):
    _use_settings_home(monkeypatch, tmp_path)
    monkeypatch.setattr(hook_http, "route_for_event", lambda event_name: hook_http.DEFAULT_OP_NAME)

    def _boom(event, *args):
        raise ImportError("no module named guard_chain")

    monkeypatch.setattr(hook_http, "payload_from_event", _boom)
    for event in ("Stop", "SubagentStop"):
        body = hook_http.evaluate_cold({"hook_event_name": event})
        _assert_no_loop(body)
        assert "broken or too old" in body["systemMessage"]
    assert _ctx(hook_http.evaluate_cold({"hook_event_name": "PreToolUse"})) is not None


def test_each_cause_has_its_own_plain_message_naming_the_log(monkeypatch, tmp_path):
    log = _use_settings_home(monkeypatch, tmp_path)
    details = {
        "not git": (_ROUTING_KEY_ERROR, "not inside a git project"),
        "not found": ("clone root /e has no live listener", "was not found or is not running"),
        "broken": ("engine error -32601: Method not found", "broken or too old"),
        "timeout": ("hook op gave no answer: timed out", "did not answer in time"),
        "other": ("engine error -32000: something", "reported an error"),
    }
    messages = set()
    for detail, phrase in details.values():
        message = hook_http.unreachable_response("Stop", detail)["systemMessage"]
        assert phrase in message
        assert str(log) in message
        messages.add(message)
    assert len(messages) == len(details)
    assert "(looked in /where)" in hook_http.unreachable_response(
        "Stop", "x", cause=hook_http.CAUSE_NOT_FOUND, where="/where"
    )["systemMessage"]


def test_a_repeat_of_a_cause_in_a_session_is_one_short_line(monkeypatch, tmp_path):
    _use_settings_home(monkeypatch, tmp_path)
    first = hook_http.unreachable_response("Stop", "listener down", session_id="s1")["systemMessage"]
    again = hook_http.unreachable_response("Stop", "listener down", session_id="s1")["systemMessage"]
    other_session = hook_http.unreachable_response("Stop", "listener down", session_id="s2")["systemMessage"]
    other_cause = hook_http.unreachable_response("Stop", "timed out", session_id="s1")["systemMessage"]
    assert "again" in again and len(again) < len(first) - 100
    assert other_session == first
    assert "again" not in other_cause


def test_an_unwritable_log_never_changes_the_answer(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(blocker))
    body = hook_http.unreachable_response("Stop", "listener down", session_id="s1")
    _assert_no_loop(body)
    assert "Details:" not in body["systemMessage"]
