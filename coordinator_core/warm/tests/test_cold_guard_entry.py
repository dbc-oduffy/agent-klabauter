"""Tests for `warm.hook_http.evaluate_cold` -- C3 of docs/plans/2026-09-01-a-guard-that-
cannot-reach-warmth-still-r.md.

Purpose: before this function existed, a caller holding a hook payload and no reachable
listener had no in-process route to a real guard verdict at all -- it either shelled out
to the cold CLI (paying a full interpreter start on the box's worst day) or, per the
problem this plan opens with, silently treated the unreachable engine as an unevaluated
command. `evaluate_cold` closes that gap: the same chain the served path runs, called
directly, with no socket and no subprocess.

Mirrors `coordinator_core/ops/tests/test_warm_guard_evaluate.py`'s own fixtures
deliberately -- `_NO_VERIFY_CMD`, `_event`, and the non-repo `cwd` default exist there for
reasons restated in that module's docstring (isolating `check_no_verify`'s verdict from
every other guard in the real chain); duplicating them here rather than importing is a
readability trade for a small, self-contained test file, not a drift risk -- both files
pin the SAME guard against the SAME real chain, so a change to one guard's behaviour
would surface identically in both.

Negative-spec: this file never calls `evaluate_cold` with a monkeypatched
`evaluate_payload_json` -- the whole point is that the REAL chain runs, in process,
producing the SAME verdict `_warm_guard_evaluate` (the served path) produces for the
identical payload.
"""

from __future__ import annotations

import asyncio

import pytest

from coordinator_core.ops import warm_guard_evaluate
from coordinator_core.warm import hook_http

_NO_VERIFY_CMD = "git commit --no-verify -m x -- foo.py"


@pytest.fixture(autouse=True)
def _floor_guard_level(monkeypatch):
    """Pin every guard to the floor so a deny still reaches the verdict this suite compares;
    under DR-475 an off-registry guard like no-verify only nudges."""
    from coordinator_core import machine_profile

    monkeypatch.setattr(machine_profile, "resolved_level", lambda _name, subagent=False: "floor")


def _event(cmd: str, *, env: dict | None = None, session_id: str = "s-cold-guard") -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "session_id": session_id,
        "cwd": "C:/Windows/Temp",
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "env": env or {},
    }


def _served(event: dict) -> dict:
    payload = hook_http.payload_from_event(event)
    return asyncio.run(warm_guard_evaluate._warm_guard_evaluate({"payload": payload}))


class TestColdMatchesServed:
    def test_a_denied_event_matches_the_served_verdict(self, monkeypatch):
        monkeypatch.delenv("COORDINATOR_OVERRIDE_NO_VERIFY", raising=False)
        event = _event(_NO_VERIFY_CMD)

        cold_body = hook_http.evaluate_cold(event)
        served_result = _served(event)

        assert served_result.get("permissionDecision") == "deny"
        hso = cold_body["hookSpecificOutput"]
        assert hso["permissionDecision"] == "deny"
        assert hso["permissionDecisionReason"] == served_result["permissionDecisionReason"]

    def test_a_no_objection_event_matches_the_served_verdict(self, monkeypatch):
        monkeypatch.delenv("COORDINATOR_OVERRIDE_NO_VERIFY", raising=False)
        event = _event("echo probe")

        cold_body = hook_http.evaluate_cold(event)
        served_result = _served(event)

        assert served_result == {}
        assert "permissionDecision" not in cold_body["hookSpecificOutput"]

    def test_caller_override_on_the_event_is_honoured_cold(self, monkeypatch):
        monkeypatch.setenv("COORDINATOR_OVERRIDE_NO_VERIFY", "0")
        event = _event(_NO_VERIFY_CMD, env={"COORDINATOR_OVERRIDE_NO_VERIFY": "1"})

        cold_body = hook_http.evaluate_cold(event)

        assert "permissionDecision" not in cold_body["hookSpecificOutput"]


class TestColdEmitsTheLoudSignal:

    def test_record_degrade_is_called_with_kind_cold_run(self, monkeypatch):
        calls = []

        def _fake_record_degrade(*args, **kwargs):
            calls.append((args, kwargs))

        monkeypatch.setattr(
            "coordinator_core.warm.telemetry.record_degrade", _fake_record_degrade
        )
        monkeypatch.delenv("COORDINATOR_OVERRIDE_NO_VERIFY", raising=False)

        hook_http.evaluate_cold(_event("echo probe"))

        assert len(calls) == 1
        _, kwargs = calls[0]
        assert kwargs.get("kind") == "cold_run"

    def test_record_degrade_fires_on_a_deny_too(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            "coordinator_core.warm.telemetry.record_degrade",
            lambda *a, **kw: calls.append(kw),
        )
        monkeypatch.delenv("COORDINATOR_OVERRIDE_NO_VERIFY", raising=False)

        hook_http.evaluate_cold(_event(_NO_VERIFY_CMD))

        assert len(calls) == 1
        assert calls[0].get("kind") == "cold_run"


class TestColdTurnsAwayWhatItCannotServe:

    def test_an_unserveable_event_is_not_answered_with_a_verdict(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            "coordinator_core.warm.telemetry.record_degrade",
            lambda *a, **kw: calls.append(kw),
        )

        out = hook_http.evaluate_cold(
            {"hook_event_name": "SessionStart", "session_id": "s-cold-guard"}
        )

        assert out == hook_http.unserved_response("SessionStart")
        assert "permissionDecision" not in out["hookSpecificOutput"]
        assert calls == []

    def test_a_missing_event_name_is_unserveable_and_not_echoed_back(self, monkeypatch):
        monkeypatch.setattr(
            "coordinator_core.warm.telemetry.record_degrade", lambda *a, **kw: None
        )

        for event in ({}, {"hook_event_name": None}, {"hook_event_name": 17}):
            out = hook_http.evaluate_cold(event)
            assert out == hook_http.unserved_response(None)
            assert out["hookSpecificOutput"]["hookEventName"] is None

    def test_a_serveable_event_still_reaches_the_chain(self, monkeypatch):
        monkeypatch.setattr(
            "coordinator_core.warm.telemetry.record_degrade", lambda *a, **kw: None
        )
        monkeypatch.delenv("COORDINATOR_OVERRIDE_NO_VERIFY", raising=False)

        out = hook_http.evaluate_cold(_event(_NO_VERIFY_CMD))

        assert out != hook_http.unserved_response("PreToolUse")


class TestColdItselfFailingStillLetsTheActProceed:

    @staticmethod
    def _explode(*args, **kwargs):
        raise RuntimeError("chain exploded")

    def test_a_chain_failure_is_not_raised_at_the_caller(self, monkeypatch):
        monkeypatch.setattr(
            "coordinator_core.bash_guards.dispatch.evaluate_payload_json", self._explode
        )
        monkeypatch.delenv("COORDINATOR_OVERRIDE_NO_VERIFY", raising=False)

        body = hook_http.evaluate_cold(_event("echo probe"))

        assert isinstance(body, dict)

    def test_a_chain_failure_carries_no_verdict_and_says_so_loudly(self, monkeypatch):
        monkeypatch.setattr(
            "coordinator_core.bash_guards.dispatch.evaluate_payload_json", self._explode
        )
        monkeypatch.delenv("COORDINATOR_OVERRIDE_NO_VERIFY", raising=False)

        body = hook_http.evaluate_cold(_event(_NO_VERIFY_CMD))

        assert "permissionDecision" not in body.get("hookSpecificOutput", {})
        assert "did not run" in body.get("systemMessage", "")
        assert "chain exploded" in body["hookSpecificOutput"]["additionalContext"]

    def test_a_chain_failure_is_durably_recorded_as_its_own_kind(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            "coordinator_core.warm.telemetry.record_degrade",
            lambda *a, **kw: calls.append(kw),
        )
        monkeypatch.setattr(
            "coordinator_core.bash_guards.dispatch.evaluate_payload_json", self._explode
        )
        monkeypatch.delenv("COORDINATOR_OVERRIDE_NO_VERIFY", raising=False)

        hook_http.evaluate_cold(_event("echo probe"))

        kinds = [kw.get("kind") for kw in calls]
        assert kinds == ["cold_run", "cold_failed"]
        assert "RuntimeError" in calls[1].get("cause", "")

    def test_a_recorder_failure_cannot_itself_deny_the_box(self, monkeypatch):
        monkeypatch.setattr(
            "coordinator_core.warm.telemetry.record_degrade", self._explode
        )
        monkeypatch.delenv("COORDINATOR_OVERRIDE_NO_VERIFY", raising=False)

        body = hook_http.evaluate_cold(_event("echo probe"))

        assert "permissionDecision" not in body.get("hookSpecificOutput", {})
