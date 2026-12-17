"""A timed-out submit that spools and also mints leaves no pending spool entry: the mint is the answer and the
spool entry retires to it, whether the mint was noted before the spool write, after it, or after the answer."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real

pytestmark = pytest.mark.complete

repo = real.repo
RUN_ID = "ask-20261215T200000-abc123"


def _ask(root: Path) -> dict:
    return real._payload(root, {"ask": "build the thing", "source": "relayed"})


def _slow_preference(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    original = mod._call_preference

    def slow(*args, **kwargs):
        time.sleep(0.7)
        return original(*args, **kwargs)

    monkeypatch.setattr(mod, "_call_preference", slow)


def _evaluate(root: Path) -> dict:
    """`mod.evaluate` with an emit that never answers, so the answer deadline lands with nothing minted."""
    release = threading.Event()
    try:
        return mod.evaluate(_ask(root), emit=lambda params, r: release.wait(30) and {})
    finally:
        release.set()


def _mint_in(call: dict, root: Path) -> None:
    """Notes RUN_ID as minted on `call` exactly as the emit thread does, with its run dir on disk."""
    (root / "state" / "warp" / RUN_ID).mkdir(parents=True, exist_ok=True)
    if root not in call["roots"]:
        call["roots"].append(root)
    token = mod._CALL.set(call)
    try:
        mod._note_minted(RUN_ID)
    finally:
        mod._CALL.reset(token)


def _arm(monkeypatch: pytest.MonkeyPatch, root: Path, when: str, resume: bool) -> list:
    """Wraps `_answer_overran` to capture the call and `_spool_envelope` to note a mint `when` ('before'/'after'
    its spool write); `resume` routes the answer through the refire branch."""
    calls: list = []
    answer = mod._answer_overran
    spool = mod._spool_envelope

    def watched(call: dict) -> dict:
        calls.append(call)
        if resume:
            call["resume"] = "warp-2026-12-15-halted-abc123"
        return answer(call)

    def spooling(*args, **kwargs):
        if when == "before":
            _mint_in(calls[0], root)
        result = spool(*args, **kwargs)
        if when == "after":
            _mint_in(calls[0], root)
        return result

    monkeypatch.setattr(mod, "_answer_overran", watched)
    monkeypatch.setattr(mod, "_spool_envelope", spooling)
    return calls


@pytest.mark.parametrize("resume", [False, True], ids=["fresh", "resume"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_a_mint_noted_around_the_spool_write_leaves_no_pending_entry(repo, monkeypatch, when: str, resume: bool) -> None:
    _slow_preference(monkeypatch)
    calls = _arm(monkeypatch, repo, when, resume)
    env = _evaluate(repo)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert "SPOOLED" in env["hookSpecificOutput"].get("additionalContext", "") + env["hookSpecificOutput"].get(
        "permissionDecisionReason", ""
    )
    assert calls and calls[0]["minted"] == [RUN_ID] and calls[0].get("spooled") is True
    assert (repo / "state" / "warp" / RUN_ID).is_dir()
    assert record.list_pending(str(repo)) == []


def test_a_timeout_with_no_mint_still_spools(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _slow_preference(monkeypatch)
    calls: list = []
    answer = mod._answer_overran
    monkeypatch.setattr(mod, "_answer_overran", lambda call: calls.append(call) or answer(call))
    env = _evaluate(repo)
    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    assert len(record.list_pending(str(repo))) == 1
    assert calls[0].get("spooled") is True and calls[0]["minted"] == []


def test_a_mint_noted_after_the_answer_retires_through_the_shared_call(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _slow_preference(monkeypatch)
    calls: list = []
    answer = mod._answer_overran
    monkeypatch.setattr(mod, "_answer_overran", lambda call: calls.append(call) or answer(call))
    _evaluate(repo)
    assert len(record.list_pending(str(repo))) == 1
    _mint_in(calls[0], repo)  # the emit thread's late note: same call dict through its copied context
    assert record.list_pending(str(repo)) == []
