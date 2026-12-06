"""A test relay that receives a JSON-RPC error envelope from the engine halts naming the engine's refusal and its
remedy, once, never as structured_reply_invalid and never retried. The whole composed ask script runs under node."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests import test_test_relay_invalid_output_halts as _sib
from coordinator_core.ops.dispatch_emit.tests.test_test_relay_invalid_output_halts import (  # noqa: F401
    _replay,
    _TESTED,
    _UNTESTED,
    _HOST_FAIL,
    HOST_LEG_OP,
    VERIFY_TESTS_LABEL,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_ledger_resume_review_floor import _unlanded_c2  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import (  # noqa: F401
    readers_cfg,
    stage_reply,
    stage_root,
)

pytestmark = _sib.pytestmark

_REFUSAL = "no recorded test verdict newer than the run base for pln-designed-playerpreview-roster-59baea"
_REMEDY = "run dispatch.test_leg for the plan, then resume"
_ENVELOPE = {
    "jsonrpc": "2.0", "id": 7,
    "error": {"code": -32602, "message": _REFUSAL, "data": {"remedy": _REMEDY}},
}
_BARE = {"jsonrpc": "2.0", "id": 8, "error": {"code": -32602, "message": _REFUSAL}}
_THROWN = "StructuredReplyInvalid: reply was not the review schema: " + json.dumps(_ENVELOPE)


def _assert_refusal_halt(out: dict, leg: str, remedy: str | None) -> None:
    halted = out["result"]["halted_by"]
    assert halted is not None and halted["halted"] == ask_compose.HALT_TEST_RELAY_INVALID, halted
    assert leg in halted["reason"] and _REFUSAL in halted["reason"] and "-32602" in halted["reason"], halted["reason"]
    assert "structured_reply_invalid" not in halted["reason"] and "invalid structured output" not in halted["reason"]
    detail = halted["next_action"]["detail"]
    assert detail.startswith("Act on the engine refusal first" if remedy else "Resolve the engine refusal"), detail
    if remedy:
        assert remedy in detail, detail


def test_thrown_envelope_halts_naming_refusal_and_remedy_without_retry(monkeypatch):
    out = _replay(monkeypatch, manifest=_TESTED, reject={VERIFY_TESTS_LABEL: _THROWN})
    assert [c["label"] for c in out["calls"]].count(VERIFY_TESTS_LABEL) == 1
    _assert_refusal_halt(out, VERIFY_TESTS_LABEL, _REMEDY)


def test_returned_envelope_halts_naming_refusal(monkeypatch):
    out = _replay(monkeypatch, manifest=_TESTED, verify_tests=_BARE)
    _assert_refusal_halt(out, VERIFY_TESTS_LABEL, None)


def test_host_leg_envelope_halts_naming_refusal(monkeypatch):
    out = _replay(monkeypatch, manifest=_UNTESTED, host={"__reject": _THROWN})
    assert HOST_LEG_OP in out["opCalls"]
    _assert_refusal_halt(out, HOST_LEG_OP, _REMEDY)


def test_a_malformed_reply_still_halts_as_invalid_structured_output(monkeypatch):
    out = _replay(monkeypatch, manifest=_TESTED, reject={VERIFY_TESTS_LABEL: _sib._INVALID})
    _sib._assert_relay_halt(out, VERIFY_TESTS_LABEL)
