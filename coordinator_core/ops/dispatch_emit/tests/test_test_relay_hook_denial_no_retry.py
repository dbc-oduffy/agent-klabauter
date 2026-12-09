"""A test relay leg denied by a PreToolUse hook is never retried and halts as its own cause; an invalid structured
reply with no hook text still recovers once. Runs the composed ask script under node via the retry-once harness."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_test_relay_invalid_retry_once import (  # noqa: F401
    _INVALID,
    _PASS,
    _legs,
    _replay,
    _unlanded_c2,
    readers_cfg,
    stage_root,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

VERIFY_TESTS_LABEL = ask_compose.VERIFY_TESTS_LABEL
_DENIAL = (
    "StructuredReplyInvalid: StructuredOutput retry cap hit; PreToolUse:Bash hook error: BLOCKED: "
    "research-first denial, schema not reached"
)


def test_hook_denial_is_not_retried_and_halts_as_its_own_cause(monkeypatch):
    out = _replay(monkeypatch, sequence={VERIFY_TESTS_LABEL: [{"__reject": _DENIAL}, _PASS]})
    assert len(_legs(out, VERIFY_TESTS_LABEL)) == 1, "an identical retry repeats a deterministic denial"
    halted = out["result"]["halted_by"]
    assert halted is not None and halted["halted"] == ask_compose.HALT_TEST_RELAY_HOOK_DENIED, halted
    assert "PreToolUse hook" in halted["reason"] and "research-first" in halted["reason"], halted["reason"]


def test_plain_invalid_reply_still_recovers_once(monkeypatch):
    out = _replay(monkeypatch, sequence={VERIFY_TESTS_LABEL: [{"__reject": _INVALID}, _PASS]})
    assert len(_legs(out, VERIFY_TESTS_LABEL)) == 2
    halted = out["result"]["halted_by"]
    assert halted is None or halted["halted"] not in (
        ask_compose.HALT_TEST_RELAY_INVALID, ask_compose.HALT_TEST_RELAY_HOOK_DENIED), halted


def test_hook_text_that_is_not_a_structured_reply_failure_does_not_halt(monkeypatch):
    out = _replay(monkeypatch, sequence={VERIFY_TESTS_LABEL: [{"__reject": "Error: tool crashed after PreToolUse note"}, _PASS]})
    halted = out["result"]["halted_by"]
    assert halted is None or halted["halted"] not in (
        ask_compose.HALT_TEST_RELAY_INVALID, ask_compose.HALT_TEST_RELAY_HOOK_DENIED), halted


def test_hook_denial_on_attempt_two_is_raised_unretried_and_halts(monkeypatch):
    out = _replay(monkeypatch, sequence={VERIFY_TESTS_LABEL: [{"__reject": _INVALID}, {"__reject": _DENIAL}, _PASS]})
    assert len(_legs(out, VERIFY_TESTS_LABEL)) == 2
    halted = out["result"]["halted_by"]
    assert halted is not None and halted["halted"] == ask_compose.HALT_TEST_RELAY_HOOK_DENIED, halted
