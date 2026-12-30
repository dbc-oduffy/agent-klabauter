"""ask_compose: a gate reply held on a peer's open merge waits and re-runs the gate; it never sets `_halted` while a wait remains."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import peer_merge_hold as pmh
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW


@pytest.fixture(autouse=True)
def _literal_script_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The composed script is asserted as formatted text, so the overflow minifier and the runner cap are lifted."""
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)

HELD = {"arm": None, "halt": None, "held": "peer-merge-open", "held_by": "ask-peer", "retry_after_s": 30}
READY = {"arm": "xs", "halt": None}


def _stub_wrap(text):
    return "  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]


def _compose() -> str:
    return compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=_stub_wrap, plan_blitz_text="stub", **REVIEW_KW,
    )


def _helper(script: str) -> str:
    tail = script.split("  async function _gateHeldRetryRun", 1)[1].split("\n  }\n", 1)[0]
    return "  async function _gateHeldRetryRun" + tail + "\n  }\n"


def _drive(replies: list) -> dict:
    """Runs the helper with a gate that answers `replies` in order and a wait stub; returns the result, waits and calls."""
    if not shutil.which("node"):
        pytest.skip("node not installed")
    helper = ask_compose._gate_held_retry_js("_wait(_secs)")
    prog = (
        "const log = () => {}; const _replies = " + json.dumps(replies) + "; let _calls = 0; const _waits = [];\n"
        "const _wait = async (s) => { _waits.push(s); };\n"
        "(async () => {\n" + helper + "\n"
        "const out = await _gateHeldRetry(async () => _replies[Math.min(_calls++, _replies.length - 1)]);\n"
        "console.log(JSON.stringify({ out, waits: _waits, calls: _calls }));\n"
        "})();\n"
    )
    done = subprocess.run(["node", "-e", prog], capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_held_literal_mirrors_peer_merge_hold():
    assert ask_compose._GATE_HELD_PEER_MERGE == pmh.PEER_MERGE_HELD


def test_held_reply_waits_then_reruns_the_gate_and_returns_the_clear_reply():
    got = _drive([HELD, HELD, READY])
    assert got["out"] == READY
    assert got["calls"] == 3
    assert got["waits"] == [30, 30]


def test_clear_reply_never_waits():
    got = _drive([READY])
    assert got == {"out": READY, "waits": [], "calls": 1}


def test_held_past_the_bound_is_a_refusal_halt_not_a_new_kind():
    got = _drive([HELD])
    assert got["calls"] == ask_compose._GATE_HELD_MAX_WAITS + 1
    assert len(got["waits"]) == ask_compose._GATE_HELD_MAX_WAITS
    halt = got["out"]["halt"]
    assert halt["kind"] == ask_compose.HALT_REFUSAL
    assert "peer-merge-open" in halt["reason"] and "ask-peer" in halt["reason"]
    assert got["out"]["arm"] is None
    assert "gate received run_id=none, root=none" in halt["reason"]
    seen = {**HELD, "received_run_id": "run-29100d", "received_root": "/repo/root"}
    reason = _drive([seen])["out"]["halt"]["reason"]
    assert "gate received run_id=run-29100d, root=/repo/root" in reason


def test_host_gate_reply_keeps_the_received_keys_on_a_held_reply():
    script = _compose()
    squashed = script.replace(" ", "")
    assert "received_run_id:r.received_run_id??null" in squashed
    assert "received_root:r.received_root??null" in squashed
    assert "received_run_id" in ask_compose._GATE_SCHEMA["properties"]


def test_a_different_held_value_is_not_waited_on():
    other = {**HELD, "held": "something-else"}
    got = _drive([other])
    assert got == {"out": other, "waits": [], "calls": 1}


def test_wait_seconds_are_clamped():
    got = _drive([{**HELD, "retry_after_s": 100000}, READY])
    assert got["waits"] == [ask_compose._GATE_HELD_MAX_WAIT_S]
    got = _drive([{**HELD, "retry_after_s": None}, READY])
    assert got["waits"] == [ask_compose._GATE_HELD_DEFAULT_WAIT_S]


def test_composed_script_routes_every_gate_leg_through_the_retry_and_defines_the_wait_leg():
    script = _compose()
    assert "async function _gateHeldRetry" in script
    assert "gate-held-wait" in _helper(script)
    assert script.count("_gateHeldRetry(async () =>") >= 1
    assert "held: r.held" in script
    assert "held" in ask_compose._GATE_SCHEMA["properties"]
