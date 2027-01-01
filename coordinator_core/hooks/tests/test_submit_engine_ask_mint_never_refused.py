"""A submit that minted never answers a deny while the minted run's token is live: the answer is an allow naming
the run and `dispatch.minted_run`, or the mint was rolled back (token consumed) and the refusal stands. Covers the
refire overrun whose launcher child minted unreported, and an engine raise after a noted mint."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, RUN_STAGE_FILE

pytestmark = pytest.mark.complete

repo = real.repo
CHILD = "ask-20261215T112100-51963b"
HALTED = "ask-20261215T112045-175f16"
SIZING = "state/sizings/2026-12/2026-12-15-resume-hrn-map-qualification-175f16.yaml"
SESSION = "sess-real-emit"


@pytest.fixture(autouse=True)
def _short_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "2.5")
    monkeypatch.setattr(mod, "_emit_join_s", lambda: 0.4)


def _payload(root: Path) -> dict:
    return real._payload(root, {"ask": "build the thing", "source": "relayed"})


def _mint_token(root: Path, run_id: str, *, sizing: str = SIZING, session: str = SESSION) -> None:
    d = root / RECORD_DIR_ROOT / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / RUN_STAGE_FILE).write_text('{"stage": "minted"}', encoding="utf-8")
    run_token.mint(root, run_id, f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs", session_id=session, sizing_rel=sizing)


def _decision(env: dict) -> str:
    return env["hookSpecificOutput"]["permissionDecision"]


def _text(env: dict) -> str:
    hso = env["hookSpecificOutput"]
    return (hso.get("permissionDecisionReason") or "") + (hso.get("additionalContext") or "")


def _refire_overran_with_unreported_mint(root: Path, monkeypatch: pytest.MonkeyPatch, *, mint: bool, session: str = SESSION) -> dict:
    """A refire whose cold spool cannot land (the deny branch of `_answer_overran`) while a launcher child
    minted its token under the same sizing and session without reporting to the call."""
    monkeypatch.setattr(mod, "_refire_fallback_spool", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_spool_envelope", lambda *a, **k: None)  # an overrun with nothing minted spools (779176)
    release = threading.Event()

    def emit(params: dict, r: Path) -> dict:
        call = mod._CALL.get()
        call["sizing"] = SIZING
        mod._note_resume(HALTED)
        if mint:  # a bare thread carries no write gate: the mint is one the call never reported
            child = threading.Thread(target=_mint_token, args=(r, CHILD), kwargs={"session": session})
            child.start()
            child.join()
        release.wait(30)
        return {}

    try:
        started = time.monotonic()
        env = mod.evaluate(_payload(root), emit=emit)
        assert time.monotonic() - started < 2.5
        return env
    finally:
        release.set()


@pytest.mark.deliberate_wall_clock(reason="bounds the hook budget against an emit blocked after its mint; blocked time burns no CPU")
def test_refire_overrun_after_an_unreported_mint_names_the_run_and_its_start_route(repo, monkeypatch):
    env = _refire_overran_with_unreported_mint(repo, monkeypatch, mint=True)
    assert _decision(env) != "deny", env
    assert CHILD in _text(env) or CHILD in str(env["hookSpecificOutput"]), env
    assert mod._MINTED_OP in _text(env) or env["hookSpecificOutput"].get("updatedInput"), env


@pytest.mark.deliberate_wall_clock(reason="bounds the hook budget against an emit blocked before any mint; blocked time burns no CPU")
def test_refire_overrun_with_no_mint_stays_a_refusal(repo, monkeypatch):
    env = _refire_overran_with_unreported_mint(repo, monkeypatch, mint=False)
    assert _decision(env) == "deny", env
    assert CHILD not in _text(env), env


@pytest.mark.deliberate_wall_clock(reason="bounds the hook budget against an emit blocked after a peer session's mint; blocked time burns no CPU")
def test_a_peer_sessions_mint_of_the_sizing_is_not_named(repo, monkeypatch):
    env = _refire_overran_with_unreported_mint(repo, monkeypatch, mint=True, session="sess-peer")
    assert _decision(env) == "deny", env
    assert CHILD not in _text(env), env


def _raise_after_noted_mint(root: Path, *, consume: bool) -> dict:
    def emit(params: dict, r: Path) -> dict:
        _mint_token(r, CHILD)
        mod._note_minted(CHILD)
        if consume:
            run_token.consume(r, CHILD)
        raise RuntimeError("engine failed after the mint")

    return mod.evaluate(_payload(root), emit=emit)


def test_an_engine_raise_after_a_noted_mint_is_an_allow_naming_the_run(repo):
    env = _raise_after_noted_mint(repo, consume=False)
    assert _decision(env) != "deny", env
    assert CHILD in _text(env) or CHILD in str(env["hookSpecificOutput"]), env
    assert mod._MINTED_OP in _text(env) or env["hookSpecificOutput"].get("updatedInput"), env


def test_an_engine_raise_after_a_rolled_back_mint_stays_a_refusal(repo):
    env = _raise_after_noted_mint(repo, consume=True)
    assert _decision(env) == "deny", env
    assert run_token.minted_at(repo, CHILD) is None


def test_a_refusal_before_any_mint_is_unchanged(repo):
    def emit(params: dict, r: Path) -> dict:
        raise RuntimeError("engine refused before minting")

    env = mod.evaluate(_payload(repo), emit=emit)
    assert _decision(env) == "deny", env


def test_the_stranded_abandon_deny_precedes_any_mint_of_the_call():
    """`_stranded_abandon_deny` answers for a run minted before the call began; the call's own mint list is empty
    there, so `_never_refused_after_mint` finds no run of this call to name and leaves that refusal."""
    call = {"roots": [Path("x")], "minted": [], "wall0": time.time(), "session": SESSION, "sizing": SIZING}
    deny_env = mod.deny("PreToolUse", "Run r is stranded past minted")
    assert mod._never_refused_after_mint(call, deny_env) is deny_env
