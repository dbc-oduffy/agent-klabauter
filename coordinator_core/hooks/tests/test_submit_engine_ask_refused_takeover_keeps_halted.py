"""A refire whose emit is refused leaves the prior halted run resumable, and the foreign-driver refusal names
the takeover key each route accepts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask import _hso, _payload
from coordinator_core.hooks.tests.test_submit_engine_ask_fresh_refire_e2e import NEW, RUN, SIZING_REL, _run_repo
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit.halted_run import SUPERSEDED_BY_REFIRE

REFUSAL = "composed ask script is over the Workflow runner's 524288-byte cap: 536321 bytes"


def _marker(rd: Path) -> dict:
    return json.loads((rd / "halted.json").read_text(encoding="utf-8"))


def _refused(params, root):
    raise ask_compose.AskComposeRefused(REFUSAL)


@pytest.mark.parametrize("status", ["halted", "resumed"])
def test_a_refused_refire_emit_restores_the_prior_marker(tmp_path, monkeypatch, status):
    root, rd = _run_repo(tmp_path, status=status)
    monkeypatch.setattr(hrr, "engine_sha", lambda: NEW)
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: pytest.fail("a superseded run must not recompose"))
    if status == "resumed":
        from coordinator_core.ops.dispatch_emit import own_records_resume

        monkeypatch.setattr(own_records_resume, "landing_resume_from_own_records", lambda r, name: object())

    out = mod.evaluate(_payload(root, {"sizing": SIZING_REL}), emit=_refused)

    assert _hso(out)["permissionDecision"] == "deny"
    assert REFUSAL in _hso(out)["permissionDecisionReason"]
    marker = _marker(rd)
    assert marker["status"] == "halted"
    assert "superseded_evidence" not in marker
    assert marker["voided_supersede"]["kind"] == SUPERSEDED_BY_REFIRE


def test_a_successful_refire_emit_still_closes_the_prior_run(tmp_path, monkeypatch):
    from coordinator_core.hooks.tests.test_submit_engine_ask import _Emit

    root, rd = _run_repo(tmp_path, status="halted")
    monkeypatch.setattr(hrr, "engine_sha", lambda: NEW)
    monkeypatch.setattr(mod, "_spawn_recompose", lambda r, run_id: pytest.fail("a superseded run must not recompose"))

    out = mod.evaluate(_payload(root, {"sizing": SIZING_REL}), emit=_Emit())

    assert _hso(out)["permissionDecision"] == "allow"
    assert _marker(rd)["status"] == "superseded"


def test_the_takeover_hint_names_the_accepted_key():
    text = (
        f"Run {RUN} is driven by session x, which is live (liveness basis b). "
        "Pass `args.takeover: {reason: \"<why>\"}` to take it over, or fire the sizing fresh (`args.fresh: true`)."
    )
    hint = mod._takeover_hint(text)
    assert "`takeover: {reason" in hint and "top-level key of engine_ask.submit" in hint
    assert mod._takeover_hint("unrelated refusal") == "unrelated refusal"
