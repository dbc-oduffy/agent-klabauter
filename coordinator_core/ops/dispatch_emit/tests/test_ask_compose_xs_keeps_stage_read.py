"""The XS minimal script keeps the blitz-stage-read leg dispatchable and still refuses every other non-executor leg."""

from __future__ import annotations

import re

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_xs_minimal_script import _compose

_LABEL_RE = re.compile(r"label: '([^']+)'")


def test_the_kept_leg_set_is_the_stage_read_the_ledger_replan_and_the_halt_commit() -> None:
    assert ask_compose._XS_KEPT_LEGS == frozenset({"blitz-stage-read", "ledger-replan", "halt-commit"})


def test_agent_emits_the_kept_leg_and_stubs_others_under_xs_minimal() -> None:
    token = ask_compose._XS_MINIMAL.set(True)
    try:
        kw = dict(phase="x", agent_type="coordinator:executor", schema={"type": "object"}, run_id="r")
        kept = ask_compose._agent("'p'", label="blitz-stage-read", **kw)
        other = ask_compose._agent("'p'", label="blitz-review", **kw)
    finally:
        ask_compose._XS_MINIMAL.reset(token)
    assert ask_compose.XS_NO_LEG_FN not in kept
    assert other == f"{ask_compose.XS_NO_LEG_FN}('blitz-review')"


def test_prune_keeps_the_kept_site_and_stubs_a_foreign_site() -> None:
    kept = "x = await agent(p, { label: 'blitz-stage-read' });"
    foreign = "x = await agent(p, { label: 'blitz-review' });"
    out = ask_compose._xs_prune_agent_sites([kept, foreign])
    assert out[0] == kept
    assert "_xsNoAgent(" in out[1] and "agent(p" not in out[1].replace("_xsNoAgent(", "")


def test_the_composed_xs_script_dispatches_stage_read_and_stubs_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs")
    live = [ln for ln in script.splitlines() if re.search(r"(?<![\w.])agent\(", ln) and "const _xsNoAgent" not in ln]
    labels = {m for ln in live for m in _LABEL_RE.findall(ln) if not m.startswith("work:")}
    assert labels <= {"blitz-stage-read", "ledger-replan", "halt-commit", "review:coordinator:code-reviewer"}, labels
    assert {"blitz-stage-read", "ledger-replan", "halt-commit"} <= labels
    assert "_xsNoAgent(" in script
    assert "the XS minimal route dispatches only its executor" in script
