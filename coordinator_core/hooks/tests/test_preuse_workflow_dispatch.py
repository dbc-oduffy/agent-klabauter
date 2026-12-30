"""Tests for the PreToolUse(Workflow) fan-in op."""

from __future__ import annotations

import threading

import pytest

from coordinator_core import dispatch_abandon
from coordinator_core.hooks import _preuse_phases as pp
from coordinator_core.hooks import preuse_workflow_dispatch as pwd
from coordinator_core.hooks.event_dispatch import dispatch_event

_PRE = "PreToolUse"


def _deny(reason):
    return {"hookSpecificOutput": {"hookEventName": _PRE, "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _ctx(text):
    return {"hookSpecificOutput": {"hookEventName": _PRE, "additionalContext": text}}


def _rewrite(**fields):
    return {"hookSpecificOutput": {"hookEventName": _PRE, "updatedInput": fields}}


def _install(monkeypatch, answers, calls=None):
    """Route each leg module to a canned answer (a value or a callable on the payload)."""
    def load(module):
        def handler(payload):
            if calls is not None:
                calls.append((module, payload))
            answer = answers.get(module, {})
            if isinstance(answer, BaseException):
                raise answer
            return answer(payload) if callable(answer) else answer
        return handler
    monkeypatch.setattr(pwd, "_load_handler", load)


def _mod(name):
    return dict(pwd.LEGS)[name]


_AUTHORING = {"tool_name": "Workflow", "session_id": "sess-1234",
              "tool_input": {"script": "export default async () => {}"}}


@pytest.mark.parametrize("op", sorted(pwd._SUBMISSION_MODULES))
def test_unanswered_message_stays_within_the_cap(op):
    out = pwd.unanswered(op, "w" * 1000)
    hso = out["hookSpecificOutput"]
    said = hso.get("permissionDecisionReason") or hso["additionalContext"]
    assert len(said) <= 280
    assert said.endswith((" before re-submitting.", " is reused, never minted twice."))


def test_every_leg_module_resolves_to_a_handler():
    for _name, module in pwd.LEGS:
        assert callable(pwd._load_handler(module))
    for module in (*pwd._SUBMISSION_MODULES.values(), pwd.ARGS_INLINE_MODULE):
        assert callable(pwd._load_handler(module))


def test_foreign_emission_deny_is_verbatim_and_later_legs_do_not_run(monkeypatch):
    calls = []
    denial = _deny("foreign emission: nope")
    _install(monkeypatch, {_mod("block_workflow_foreign_emission"): denial}, calls)

    out = pwd._handler(dict(_AUTHORING))

    assert out == denial
    assert [m for m, _ in calls] == [_mod("block_workflow_foreign_emission")]


def test_authoring_payload_yields_trampoline_context(monkeypatch):
    _install(monkeypatch, {_mod("nudge_workflow_authoring_trampoline"): {
        "hookSpecificOutput": {"hookEventName": _PRE, "permissionDecision": "allow",
                               "additionalContext": "trampoline offer"}}})

    out = pwd._handler(dict(_AUTHORING))

    assert out["hookSpecificOutput"]["additionalContext"] == "trampoline offer"
    assert "permissionDecision" not in out["hookSpecificOutput"]


def test_nothing_to_say_is_empty(monkeypatch):
    _install(monkeypatch, {})
    assert pwd._handler(dict(_AUTHORING)) == {}


def test_unanswered_engine_ask_submission_is_the_named_deny(monkeypatch):
    payload = {"tool_name": "Workflow", "tool_input": {"name": "coordinator:engine-ask"}}
    _install(monkeypatch, {pwd._SUBMISSION_MODULES["hooks.submit_engine_ask"]: {}})

    out = pwd._handler(payload)

    assert out == pwd.workflow_deny("no envelope")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "state/warp" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("reason", [
    "coordinator: SPOOLED as 0123456789abcdef: do not resubmit.",
    "coordinator: NOT SPOOLED: the engine gave no answer and the ask could not be spooled;",
])
def test_door_receipt_deny_for_a_submission_returns_verbatim(monkeypatch, reason):
    receipt = _deny(reason)
    _install(monkeypatch, {pwd._SUBMISSION_MODULES["hooks.submit_engine_ask"]: receipt})

    out = pwd._handler({"tool_name": "Workflow", "tool_input": {"name": "coordinator:engine-ask"}})

    assert out == receipt
    assert "updatedInput" not in out["hookSpecificOutput"]


@pytest.mark.parametrize("answer", [RuntimeError("boom"), {}])
def test_unanswered_bug_blitz_submission_is_told_not_denied(monkeypatch, answer):
    calls = []
    _install(monkeypatch, {pwd._SUBMISSION_MODULES["hooks.submit_bug_blitz"]: answer}, calls)

    out = pwd._handler({"tool_name": "Workflow", "tool_input": {"name": "bug-blitz"}})

    assert "permissionDecision" not in out["hookSpecificOutput"]
    assert "updatedInput" not in out["hookSpecificOutput"]
    assert "re-submit the identical call" in out["hookSpecificOutput"]["additionalContext"]
    assert out["systemMessage"] == out["hookSpecificOutput"]["additionalContext"]
    assert len(calls) == 1


def test_unanswered_bug_blitz_carrying_its_own_script_is_still_judged(monkeypatch):
    refusing = pwd.LEGS[0][1]
    _install(monkeypatch, {pwd._SUBMISSION_MODULES["hooks.submit_bug_blitz"]: {}, refusing: _deny("foreign script")})

    out = pwd._handler({"tool_name": "Workflow", "tool_input": {"name": "bug-blitz", "scriptPath": "mine.js"}})

    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "foreign script" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("name, said", [
    ("bug-blitz", "re-submit the identical call"),
    ("engine-ask", "The run may exist"),
])
def test_a_submission_stopped_at_the_deadline_is_told(monkeypatch, name, said):
    def stop(phase):
        raise pwd._preuse_phases.DeadlineStop(phase)

    _install(monkeypatch, {})
    monkeypatch.setattr(pwd, "check_deadline", stop)

    out = pwd._handler({"tool_name": "Workflow", "tool_input": {"name": name}})

    assert "hook timed out" in str(out) and said in str(out)


def test_submission_rewrite_is_the_payload_later_legs_judge(monkeypatch):
    calls = []
    fired = {"scriptPath": "emitted.js"}
    _install(monkeypatch, {pwd._SUBMISSION_MODULES["hooks.submit_engine_ask"]: _rewrite(**fired)}, calls)

    out = pwd._handler({"tool_name": "Workflow", "tool_input": {"name": "engine-ask"}})

    leg_calls = [p for m, p in calls if m != pwd._SUBMISSION_MODULES["hooks.submit_engine_ask"]]
    assert leg_calls and all(p["tool_input"] == fired for p in leg_calls)
    assert out["hookSpecificOutput"]["updatedInput"] == fired


def test_submission_answer_without_script_is_refused_with_its_words(monkeypatch):
    _install(monkeypatch, {pwd._SUBMISSION_MODULES["hooks.submit_bug_blitz"]: _ctx("bad args")})

    out = pwd._handler({"tool_name": "Workflow", "tool_input": {"name": "bug-blitz"}})

    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "bad args" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.deliberate_wall_clock(reason="the submit handler must outlast the hook deadline; blocked time burns no CPU")
@pytest.mark.parametrize("name,op", [
    ("coordinator:engine-ask", "hooks.submit_engine_ask"),
    ("coordinator:bug-blitz", "hooks.submit_bug_blitz"),
])
def test_cut_off_submission_through_dispatch_event_is_the_unanswered_envelope(monkeypatch, name, op):
    release = threading.Event()
    _install(monkeypatch, {pwd._SUBMISSION_MODULES[op]: lambda _p: release.wait(3.0) and {}})
    # The nested frame gets the later deadline, so the outer one stops first even on a coarse timer.
    deadlines = iter([dispatch_abandon.REPLY_MARGIN_SECS + 0.6])
    monkeypatch.setattr(pp, "_door_deadline_s", lambda: next(deadlines, dispatch_abandon.REPLY_MARGIN_SECS + 2.0))
    try:
        out = dispatch_event({"hook_event_name": _PRE, "tool_name": "Workflow", "tool_input": {"name": name}})
    finally:
        release.set()
    own = pwd.unanswered(op, "hook timed out")
    said = own.get("systemMessage") or own["hookSpecificOutput"]["permissionDecisionReason"]
    assert out == {"systemMessage": said,
                   "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": said}}


def test_non_stub_call_never_reaches_a_submit_op(monkeypatch):
    calls = []
    _install(monkeypatch, {}, calls)
    pwd._handler(dict(_AUTHORING))
    assert not [m for m, _ in calls if m in pwd._SUBMISSION_MODULES.values()]


def test_unmodeled_rewrite_is_threaded_and_survives_without_a_later_rewrite(monkeypatch):
    calls = []
    pinned = {"script": "pinned"}
    _install(monkeypatch, {_mod("block_workflow_unmodeled_agent"): _rewrite(**pinned)}, calls)

    out = pwd._handler(dict(_AUTHORING))

    later = [p for m, p in calls if m == _mod("strip_worktree_isolation")]
    assert later[0]["tool_input"] == pinned
    assert out["hookSpecificOutput"]["updatedInput"] == pinned


def test_later_rewriter_supersedes_threaded_script_and_args_merge(monkeypatch):
    _install(monkeypatch, {
        pwd.ARGS_INLINE_MODULE: _rewrite(args={"a": 1}),
        _mod("block_workflow_unmodeled_agent"): _rewrite(script="pinned"),
        _mod("strip_worktree_isolation"): _rewrite(script="stripped"),
    })
    payload = {"tool_name": "Workflow",
               "tool_input": {"script": "s", "args": {"argsFile": "f", "argsSha256": "h"}}}

    out = pwd._handler(payload)

    assert out["hookSpecificOutput"]["updatedInput"] == {"args": {"a": 1}, "script": "stripped"}


def test_admitted_submission_drops_path_and_preserves_later_rewrite(monkeypatch, tmp_path):
    from coordinator_core.hooks.allow_emitted_workflow_fire import ReceiptScriptSnapshot, receipt_script_snapshot
    from coordinator_core.ops.dispatch_emit import script_tier_admission as admission

    snapshot = ReceiptScriptSnapshot(tmp_path / "ask.mjs", b"original")
    monkeypatch.setattr(admission, "admitted_snapshot", lambda *a, **kw: snapshot)
    seen = []
    _install(monkeypatch, {
        pwd._SUBMISSION_MODULES["hooks.submit_engine_ask"]: _rewrite(scriptPath="ask.mjs", args={"a": 1}),
        _mod("block_workflow_foreign_emission"): lambda payload: seen.append(receipt_script_snapshot(payload)) or {},
        _mod("block_workflow_unmodeled_agent"): _rewrite(script="pinned", args={"a": 1}),
        _mod("strip_worktree_isolation"): _rewrite(script="stripped"),
        _mod("allow_emitted_workflow_fire"): lambda payload: seen.append(receipt_script_snapshot(payload)) or {},
    })
    out = pwd._handler({"tool_name": "Workflow", "tool_input": {"name": "engine-ask"}})
    assert seen == [snapshot, snapshot]
    assert out["hookSpecificOutput"]["updatedInput"] == {"script": "stripped", "args": {"a": 1}}


@pytest.mark.parametrize("tier_answer", [{}, RuntimeError("tier leg failed")])
def test_admitted_bytes_remain_bound_when_tier_leg_is_skipped(monkeypatch, tmp_path, tier_answer):
    from coordinator_core.hooks.allow_emitted_workflow_fire import ReceiptScriptSnapshot
    from coordinator_core.ops.dispatch_emit import script_tier_admission as admission

    snapshot = ReceiptScriptSnapshot(tmp_path / "ask.mjs", b"original")
    snapshots = iter((snapshot, None))
    monkeypatch.setattr(admission, "admitted_snapshot", lambda *a, **kw: next(snapshots))
    _install(monkeypatch, {
        _mod("block_workflow_unmodeled_agent"): tier_answer,
        _mod("allow_emitted_workflow_fire"): {
            "hookSpecificOutput": {"hookEventName": _PRE, "permissionDecision": "allow",
                                   "permissionDecisionReason": "receipt verified"},
        },
    })
    payload = {"tool_name": "Workflow", "tool_input": {"scriptPath": str(snapshot.path), "args": {"a": 1}}}
    hso = pwd._handler(payload)["hookSpecificOutput"]
    assert hso["updatedInput"] == {"script": "original", "args": {"a": 1}}
    assert hso["permissionDecision"] == "allow"
    assert hso["permissionDecisionReason"] == "receipt verified"


@pytest.mark.parametrize("tier_answer", [{}, RuntimeError("tier leg failed")])
def test_unchanged_admitted_path_survives_skipped_tier_leg(monkeypatch, tmp_path, tier_answer):
    from coordinator_core.hooks.allow_emitted_workflow_fire import ReceiptScriptSnapshot
    from coordinator_core.ops.dispatch_emit import script_tier_admission as admission

    snapshot = ReceiptScriptSnapshot(tmp_path / "ask.mjs", b"original")
    monkeypatch.setattr(admission, "admitted_snapshot", lambda *a, **kw: snapshot)
    _install(monkeypatch, {_mod("block_workflow_unmodeled_agent"): tier_answer})
    original = {"scriptPath": "./ask.mjs", "args": {"a": 1}}
    out = pwd._handler({"tool_name": "Workflow", "tool_input": original})
    assert out["hookSpecificOutput"]["updatedInput"] == original


def test_no_admission_does_not_make_an_inline_handoff(monkeypatch, tmp_path):
    from coordinator_core.ops.dispatch_emit import script_tier_admission as admission

    monkeypatch.setattr(admission, "admitted_snapshot", lambda *a: None)
    _install(monkeypatch, {})
    payload = {"tool_name": "Workflow", "tool_input": {"scriptPath": str(tmp_path / "ask.mjs")}}
    assert pwd._handler(payload) == {}


def test_raising_leg_is_skipped_and_later_legs_still_run(monkeypatch):
    _install(monkeypatch, {
        _mod("block_workflow_foreign_emission"): RuntimeError("x"),
        _mod("nudge_workflow_authoring_trampoline"): _ctx("still here"),
    })

    out = pwd._handler(dict(_AUTHORING))

    assert out["hookSpecificOutput"]["additionalContext"] == "still here"


def test_allow_reasons_and_contexts_join_in_order(monkeypatch):
    def allow(reason, ctx):
        return {"hookSpecificOutput": {"hookEventName": _PRE, "permissionDecision": "allow",
                                       "permissionDecisionReason": reason, "additionalContext": ctx}}
    _install(monkeypatch, {
        _mod("strip_worktree_isolation"): allow("r1", "c1"),
        _mod("allow_emitted_workflow_fire"): allow("r2", "c2"),
    })

    hso = pwd._handler(dict(_AUTHORING))["hookSpecificOutput"]

    assert hso["permissionDecision"] == "allow"
    assert hso["permissionDecisionReason"] == "r1\n\nr2"
    assert hso["additionalContext"] == "c1\n\nc2"


def test_not_workflow_shaped_input_does_not_crash(monkeypatch):
    _install(monkeypatch, {})
    assert pwd._handler({"tool_name": "Workflow", "tool_input": "not json"}) == {}


@pytest.mark.parametrize("name", ["engine-ask", "x:bug-blitz"])
def test_submission_names_match_stub_and_namespaced_stub(name):
    assert pwd._submission_op({"tool_name": "Workflow", "tool_input": {"name": name}}) is not None
    assert pwd._submission_op({"tool_name": "Workflow", "tool_input": {"name": name + "-x"}}) is None
