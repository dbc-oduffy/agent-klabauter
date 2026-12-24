"""hooks.preuse_monitor_dispatch: the threshold-watch shape advises, per-occurrence streams pass, DoE parity (timer-only commands are native-only, outside parity)."""

from __future__ import annotations

import pytest

from coordinator_core.hooks import preuse_monitor_dispatch as pm
from coordinator_core.hooks.tests import _doe_script_parity as parity

SCRIPT = "preuse-monitor-dispatch"
THRESHOLD = ["tail -f build.log | grep -m1 FAILED", "while true; do sleep 1; done | head -1", "tail -F x | grep -q ERR"]
STREAMS = ["gh run watch 123", "tail -f app.log | grep ERROR", "", "echo hi"]


def _call(command, tool="Monitor"):
    return pm._handler({"payload": {"tool_name": tool, "tool_input": {"command": command}}})


@pytest.mark.parametrize("command", THRESHOLD)
def test_threshold_watch_advises_and_never_denies(command: str) -> None:
    out = _call(command)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    assert "permissionDecision" not in out
    assert pm.ADVISORY in out["additionalContext"]


@pytest.mark.parametrize("command", STREAMS)
def test_per_occurrence_streams_pass(command: str) -> None:
    assert _call(command) == {}


def test_other_tool_and_malformed_input_pass() -> None:
    assert _call(THRESHOLD[0], tool="Bash") == {}
    assert pm._handler({"payload": {"tool_name": "Monitor", "tool_input": "x"}}) == {}


@pytest.mark.parametrize("command", THRESHOLD + STREAMS)
def test_parity_with_doe_script(command: str) -> None:
    event = {"tool_name": "Monitor", "tool_input": {"command": command}}
    doe = parity.run_doe_script(SCRIPT, event)
    out = pm._handler({"payload": event})
    if not doe:
        assert out == {}
        return
    assert doe["hookSpecificOutput"]["additionalContext"]  # same shapes speak; the native wording is shorter
    assert out["hookSpecificOutput"]["additionalContext"].removeprefix("[coordinator] ") == pm.ADVISORY


@pytest.mark.parametrize("command", ["sleep 1790; echo t", "sleep 30", "sleep 1.5m && echo done", "sleep 30\n"])
def test_timer_only_monitor_points_to_existing_completion(command: str) -> None:
    out = _call(command)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    assert out["additionalContext"].endswith(pm.TIMER_ONLY_ADVISORY)
    assert "permissionDecision" not in out


@pytest.mark.parametrize("command", ["sleep 2; tail -f app.log", "sleep 2; echo t; date", "sleep 2; echo $status"])
def test_commands_with_work_or_dynamic_output_keep_their_existing_behavior(command: str) -> None:
    assert _call(command) == {}
