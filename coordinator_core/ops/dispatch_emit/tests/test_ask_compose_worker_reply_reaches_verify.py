"""The verify prompt of a run whose workers replied quotes those replies.

The whole composed script runs under node: the evidence helpers are declared below the verify prompt that calls them,
so a `const` they read there is still unset at that moment and only a full run shows it."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_ledger_resume_review_floor import (  # noqa: F401
    _CARRIED,
    _prep,
    _resumed,
    _script,
    _unlanded_c2,
    stage_root,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _verify_prompt(monkeypatch, reply: str) -> str:
    reviewed = {"verdicts": {"review": {"wave": [_CARRIED]}}}  # an earlier review stands, so the run reaches verify
    out = _resumed(_script(monkeypatch, resume_phases=reviewed), prep_reply=_prep(1), replies_extra={"work:C2": reply})
    return next(call["prompt"] for call in out["calls"] if call["label"] == "verify")


def test_the_verify_prompt_quotes_the_workers_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = _verify_prompt(monkeypatch, "DONE: C2 wrote the heron paragraph")
    assert "Worker-reply evidence unavailable" not in prompt
    assert '"reply_quote":"DONE: C2 wrote the heron paragraph"' in prompt


def test_a_long_reply_is_cut_at_the_cap_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = _verify_prompt(monkeypatch, "DONE: " + "h" * 2000)
    assert "h" * 1194 + " [worker reply quoted to 1200 chars; truncated" in prompt
    assert "h" * 1195 not in prompt
