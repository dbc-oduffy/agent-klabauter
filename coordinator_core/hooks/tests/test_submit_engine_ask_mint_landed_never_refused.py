"""A submit whose mint landed before the hook budget ran out never reads as refused: at default arguments
`evaluate` answers allow, names every run the call minted, names the call that starts it, and rewrites the
tool input off the submission (a passed-through submit would run again and duplicate the run)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks._engine_ask_gates import SUCCESSOR_RUN_KEY
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_STAGE_FILE

pytestmark = pytest.mark.complete

repo = real.repo
RUN_A = "ask-20261215T100000-aaaaaa"
RUN_B = "ask-20261215T100001-bbbbbb"


@pytest.fixture(autouse=True)
def _short_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "2.5")
    monkeypatch.setattr(mod, "_emit_join_s", lambda: 0.4)


def _payload(root: Path) -> dict:
    return real._payload(root, {"ask": "build the thing", "source": "relayed"})


def _stage_run(root: Path, run_id: str) -> None:
    d = root / RECORD_DIR_ROOT / run_id
    d.mkdir(parents=True)
    (d / RUN_STAGE_FILE).write_text('{"stage": "minted"}', encoding="utf-8")


def _mint_then_block(root_dir_ids: list, release: threading.Event, publish: str = "note"):
    """An emit that mints `root_dir_ids` and then blocks past the emit join. `note` reports each id the way
    the engine does (`_note_minted`) with its run dir staged; `token` commits only the write gate (the run
    token landed, no run dir yet); `token-anonymous` commits the gate with no id."""

    def emit(params: dict, root: Path) -> dict:
        gate = run_token.WRITE_GATE.get()
        for rid in root_dir_ids:
            if publish == "note":
                _stage_run(root, rid)
                mod._note_minted(rid)
            elif publish == "token":
                gate.begin()
                gate.commit(rid)
        if publish == "token-anonymous":
            gate.begin()
            gate.commit()
        release.wait(30)
        return {"path": str(root / "never.js"), "run_id": (root_dir_ids or [""])[0]}

    return emit


def _answer(env: dict) -> tuple:
    hso = env["hookSpecificOutput"]
    return hso["permissionDecision"], (hso.get("permissionDecisionReason") or "") + (hso.get("additionalContext") or ""), hso


def _evaluate(root: Path, ids: list, publish: str = "note") -> dict:
    release = threading.Event()
    try:
        started = time.monotonic()
        env = mod.evaluate(_payload(root), emit=_mint_then_block(ids, release, publish))
        assert time.monotonic() - started < 2.5
    finally:
        release.set()
    return env


def _assert_minted_not_refused(env: dict, ids: list, submission: dict) -> None:
    decision, text, hso = _answer(env)
    assert decision != "deny", env
    for rid in ids:
        assert rid in text or hso.get(SUCCESSOR_RUN_KEY) == rid, env
    assert mod._MINTED_OP in text or hso.get("updatedInput"), f"no start call named: {env}"
    updated = hso.get("updatedInput")
    assert updated is not None, f"allow must rewrite the input off the submission: {env}"
    assert updated != submission["tool_input"] and updated.get("name") != submission["tool_input"]["name"], env


@pytest.mark.deliberate_wall_clock(reason="bounds the hook budget against an emit blocked after its mint; blocked time burns no CPU")
def test_single_minted_run_without_a_script_is_not_refused(repo):
    env = _evaluate(repo, [RUN_A])
    _assert_minted_not_refused(env, [RUN_A], _payload(repo))


@pytest.mark.deliberate_wall_clock(reason="bounds the hook budget against an emit blocked after its mint; blocked time burns no CPU")
def test_several_minted_runs_none_startable_are_not_refused(repo):
    env = _evaluate(repo, [RUN_A, RUN_B])
    _assert_minted_not_refused(env, [RUN_A, RUN_B], _payload(repo))


@pytest.mark.deliberate_wall_clock(reason="bounds the hook budget against an emit blocked after its mint; blocked time burns no CPU")
def test_committed_gate_with_the_id_only_on_the_token_is_not_refused(repo):
    env = _evaluate(repo, [RUN_A], publish="token")
    _assert_minted_not_refused(env, [RUN_A], _payload(repo))


@pytest.mark.deliberate_wall_clock(reason="bounds the hook budget against an emit blocked after its mint; blocked time burns no CPU")
def test_committed_gate_with_no_id_resolved_is_not_refused_and_names_the_lookup(repo):
    env = _evaluate(repo, [], publish="token-anonymous")
    decision, text, hso = _answer(env)
    assert decision != "deny", env
    assert mod._MINTED_OP in text, env
    assert hso.get("updatedInput") is not None and hso["updatedInput"] != _payload(repo)["tool_input"], env


def test_a_null_root_with_minted_ids_is_not_refused():
    env = mod._minted_start_envelope(None, [RUN_A, RUN_B], time.monotonic() + 0.5)
    decision, text, hso = _answer(env)
    assert decision != "deny", env
    assert RUN_A in text and RUN_B in text and mod._MINTED_OP in text, env
    assert hso.get("updatedInput") is not None, env


@pytest.mark.deliberate_wall_clock(reason="bounds the hook budget against an emit blocked before any mint; blocked time burns no CPU")
def test_an_overrun_before_any_mint_names_no_run(repo):
    """The other side: with nothing minted the answer claims no run, so the assertions above can fail."""
    release = threading.Event()
    try:
        env = mod.evaluate(_payload(repo), emit=_mint_then_block([], release, publish="none"))
    finally:
        release.set()
    _decision, text, _hso = _answer(env)
    assert RUN_A not in text and "after minting run" not in text, env
