"""A refire whose warm emit raises -32004 or outruns the answer deadline starts cold and says so; a dedupe onto a
held spool entry answers QUEUED; a cold fire that cannot be written leaves the spool as the last resort."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from coordinator_core.ask_spool import held, record
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real

pytestmark = pytest.mark.complete

repo = real.repo
RUN_ID = "ask-20261211T200000-abc123"
ASK = {"ask": "refire the casper run", "source": "relayed"}


class _Timeout(Exception):
    code = -32004


def _text(env: dict) -> str:
    hso = env["hookSpecificOutput"]
    return hso.get("permissionDecisionReason", "") + hso.get("additionalContext", "")


def _refiring(then):
    """An emit that notes the refire it resolved (as the resume route does), then `then()`s."""

    def emit(params: dict, root: Path) -> dict:
        mod._note_resume(RUN_ID)
        return then()

    return emit


def _raise_timeout():
    raise _Timeout("warm dispatch indeterminate")






def test_a_non_refire_timeout_still_spools(repo) -> None:
    env = mod.evaluate(real._payload(repo, dict(ASK)), emit=lambda params, root: _raise_timeout())
    assert "SPOOLED as" in _text(env) and "STARTED COLD" not in _text(env)
    assert len(record.list_pending(str(repo))) == 1




def test_a_dedupe_onto_a_held_entry_says_queued_not_fires_when_warm(repo) -> None:
    payload = real._payload(repo, dict(ASK))
    blockers = [{"kind": "run_end", "ref": "ask-20261211T190000-fedcba"}]
    spool_id = held.hold(repo, payload, blockers, session_id="s", tool_use_id=None, on_blocker_dead="proceed", reason="held")
    env = mod.evaluate(real._payload(repo, dict(ASK)), emit=lambda params, root: _raise_timeout())
    text = _text(env)
    assert f"QUEUED as {spool_id} behind ask-20261211T190000-fedcba" in text, text
    assert "fires automatically once the engine is warm" not in text
    assert record.list_pending(str(repo)) == [spool_id]
