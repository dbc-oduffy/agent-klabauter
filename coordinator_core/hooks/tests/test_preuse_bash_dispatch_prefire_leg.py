"""preuse_bash_dispatch: the render-phase deadline holds the computed chain verdict."""

from __future__ import annotations

import threading

import pytest

from coordinator_core.bash_guards import dispatch as chain
from coordinator_core.hooks import _preuse_phases as pp
from coordinator_core.hooks import preuse_bash_dispatch as mod
from coordinator_core.session import em_turn_count as etc

_CHAIN_ADV = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "chain"}}


def _run() -> dict:
    return mod._handler({"payload": {"tool_name": "Bash", "tool_input": {"command": "ls"},
                                     "session_id": "s", "cwd": "."}})


def _overrun(phase):
    raise pp.DeadlineStop(phase)


def test_render_deadline_stop_returns_the_computed_chain_verdict(monkeypatch):
    monkeypatch.setattr(chain, "evaluate_payload_json", lambda *a, **k: _CHAIN_ADV)
    monkeypatch.setattr(mod, "check_deadline", _overrun)
    assert _run() == _CHAIN_ADV


def test_render_deadline_stop_with_no_chain_verdict_fails_open(monkeypatch):
    monkeypatch.setattr(chain, "evaluate_payload_json", lambda *a, **k: None)
    monkeypatch.setattr(mod, "check_deadline", _overrun)
    assert _run() == pp.no_advisory()


def test_a_reset_the_chain_allowed_is_not_refused_when_a_later_leg_runs_late(monkeypatch):
    from coordinator_core.hooks import _unjudged_work_loss as loss
    from coordinator_core.warm import server

    monkeypatch.setattr(chain, "evaluate_payload_json", lambda *a, **k: None)
    monkeypatch.setattr(mod, "check_deadline", _overrun)
    monkeypatch.setattr(loss, "_waiting", {})
    payload = {"hook_event_name": "PreToolUse", "session_id": "late-leg", "tool_name": "Bash",
               "tool_input": {"command": "git reset --hard"}}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "hooks.preuse_bash_dispatch", "params": {"payload": payload}}
    reply = {"jsonrpc": "2.0", "id": 1, "result": mod._handler({"payload": payload})}
    assert loss.REFUSAL not in str(server._settle_unjudged(msg, reply, None))


@pytest.mark.deliberate_wall_clock(reason="bounds the door deadline a blocked render leg must not outwait; blocked time burns no CPU")
def test_render_overrun_in_flight_fails_open(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(pp, "_door_deadline_s", lambda: 0.5)
    monkeypatch.setattr(pp.dispatch_abandon, "REPLY_MARGIN_SECS", 0.05)
    monkeypatch.setattr(chain, "evaluate_payload_json", lambda *a, **k: None)
    monkeypatch.setattr(etc, "record_launch", lambda params: release.wait(3.0) and None)
    try:
        assert _run() == pp.no_advisory()
    finally:
        release.set()
