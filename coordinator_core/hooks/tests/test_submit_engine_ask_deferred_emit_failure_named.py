"""The hook's deferred minted start ends at once on a recorded `emit-failed:` refusal and quotes it to the starter."""

from __future__ import annotations

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_defer_slow_emit import _agent_calls, _node, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit import emit_failure, minted_run

pytestmark = pytest.mark.complete

RUN = "warp-x-9929be-20261208T131836-5161eb"
SIZING = "state/sizings/2026-12/x-9929be.yaml"


def _record(repo):
    assert emit_failure.record(repo, RUN, sizing_rel=SIZING, refusal="ValueError: plan state broke", session_id="s1")


def test_refusal_log_is_the_emit_failure_copy():
    assert mod.REFUSAL_LOG_REL is emit_failure.REFUSAL_LOG_REL
    assert mod.append_refusal_log is emit_failure.append_refusal_log




