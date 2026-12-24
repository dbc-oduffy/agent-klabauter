"""A file, agent, search, workflow or message call whose guards run late or crash is allowed with a visible notice and
one line in the fail-open log. Shell calls: `test_late_guards_are_never_silent.py`."""

import threading
import time

import pytest

from coordinator_core import _settings_home, dispatch_abandon
from coordinator_core.hooks import _preuse_phases as pp
from coordinator_core.hooks import _unjudged_work_loss as uwl
from coordinator_core.hooks import event_dispatch as ed
from coordinator_core.warm import hook_http

_TOOLS = ["Write", "Edit", "Agent", "Workflow", "SendMessage", "Read", "Grep"]


@pytest.fixture
def log(monkeypatch, tmp_path):
    """The fail-open log's lines, once one was written or two seconds went by."""
    home = tmp_path / "settings"
    monkeypatch.setattr(_settings_home, "settings_home", lambda: home)
    path = home / "state" / hook_http.FAILURE_LOG_NAME

    def lines(wait=2.0):
        end = time.monotonic() + wait
        while not path.exists() and time.monotonic() < end:
            time.sleep(0.02)
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    return lines


@pytest.fixture(autouse=True)
def no_reply_margin(monkeypatch):
    """trap: a deadline shorter than the reply margin stops every frame before its first op."""
    monkeypatch.setattr(dispatch_abandon, "REPLY_MARGIN_SECS", 0.0)


@pytest.fixture
def ops(monkeypatch):
    """Answer the frame's ops from a table: a value, `LATE` (outlasts the deadline) or `CRASH`."""
    release = threading.Event()
    answers: dict = {}
    ran: list = []

    def call(op, _event):
        ran.append(op)
        answer = answers.get(op, {})
        if answer == "LATE":
            release.wait(10.0)
            return {}
        return ed._BROKEN if answer == "CRASH" else answer

    monkeypatch.setattr(ed, "_call_op", call)
    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 0.5)
    yield answers, ran
    release.set()


def _event(tool, name="PreToolUse"):
    return {"hook_event_name": name, "tool_name": tool, "tool_input": {}, "session_id": "late"}


def _told(out, tool):
    said = f"the {tool} guards did not finish; allowed, not evaluated"
    return said in out.get("systemMessage", "") and said in out["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("how", ["LATE", "CRASH"])
@pytest.mark.parametrize("tool", _TOOLS)
def test_a_guard_without_a_verdict_is_told_and_logged_once(ops, log, tool, how):
    answers, ran = ops
    guard = ed._deny_ops(_event(tool))[-1]
    answers[guard] = how
    out = ed.dispatch_event(_event(tool))
    assert guard in ran
    assert _told(out, tool) and "permissionDecision" not in out["hookSpecificOutput"], out
    assert len(log()) == 1 and f"the {tool} guards" in log()[0] and "session=late" in log()[0], log()


@pytest.mark.parametrize("how", ["LATE", "CRASH"])
@pytest.mark.parametrize("tool", ["Bash", "Write"])
def test_a_plugin_leg_without_a_verdict_is_told_beside_the_engine_answer(ops, log, tool, how):
    answers, _ran = ops
    guard = ed._deny_ops(_event(tool))[0]
    leg = next(op for op in ed._deny_ops(_event(tool)) if op.startswith(ed._PLUGIN_LEG_PREFIX))
    answers[guard] = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "from the engine"}}
    answers[leg] = how
    out = ed.dispatch_event(_event(tool))
    assert "from the engine" in out["hookSpecificOutput"]["additionalContext"] and _told(out, tool), out
    assert "permissionDecision" not in out["hookSpecificOutput"] and len(log()) == 1, (out, log())


def test_a_last_plugin_leg_that_gave_up_at_the_deadline_is_told_once(ops, log, monkeypatch):
    from coordinator_core.hooks import plugin_script_legs as legs

    answers, _ran = ops
    leg = ed._deny_ops(_event("Write"))[-1]
    answers[leg] = legs._miss("pretooluse-config-abs-path-guard", "direct_timeout")
    monkeypatch.setattr(pp, "past_deadline", lambda: bool(_ran) and _ran[-1] == leg)
    out = ed.dispatch_event(_event("Write"))
    assert _told(out, "Write") and len(log()) == 1, (out, log())


def test_an_advisory_op_running_late_after_the_guards_is_no_missing_verdict(ops, log):
    answers, ran = ops
    frame = ed.ops_for("PreToolUse", "SendMessage")
    guard = ed._deny_ops(_event("SendMessage"))[-1]
    late = frame[frame.index(guard) + 1]
    answers[late] = "LATE"
    assert ed.dispatch_event(_event("SendMessage")) == {} and log(0.2) == []
    assert ran[-1] == late


def test_a_crashed_guard_does_not_stop_the_next_one_from_denying(ops, log):
    answers, _ran = ops
    first, *_rest, last = ed._deny_ops(_event("Agent"))
    answers[first] = "CRASH"
    answers[last] = {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "no"}}
    out = ed.dispatch_event(_event("Agent"))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny", out


@pytest.mark.parametrize("event", [_event("AskUserQuestion"), _event("Write", "PostToolUse")])
def test_a_frame_that_cannot_deny_stays_silent(ops, log, event):
    answers, ran = ops
    for op in ed.ops_for(event["hook_event_name"], event["tool_name"]):
        answers[op] = "LATE"
    assert ed.dispatch_event(event) == {} and log(0.2) == []
    assert ran


def test_a_nested_dispatcher_that_runs_late_is_told_once(monkeypatch, log, tmp_path):
    from coordinator_core.hooks import preuse_write_dispatch as pwd

    release = threading.Event()
    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 1.0)
    asked = []
    monkeypatch.setattr(pwd, "evaluate", lambda *_a, **_k: asked.append(1) or (release.wait(10.0) and None))
    event = {**_event("Write"), "tool_input": {"file_path": str(tmp_path / "a.txt"), "content": "x"}, "cwd": str(tmp_path)}
    out = ed.dispatch_event(event)
    release.set()
    assert asked and _told(out, "Write"), out
    assert len(log()) == 1, log()


@pytest.mark.parametrize("command, form", [
    ("git reset --h", "git reset --hard"), ("git reset --ha HEAD~1", "git reset --hard"),
    ("git clean --f -d", "git clean -f"), ("git clean --fo -d", "git clean -f"),
    ("git clean --f --d", None), ("git reset --soft HEAD~1", None),
])
def test_git_takes_any_unambiguous_start_of_a_long_option(command, form):
    assert (uwl.form_of(command) or (None,))[0] == form
