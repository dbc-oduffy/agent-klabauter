"""A submission owns only the runs its own call published: two submissions of one session never claim each
other's run, and a preminted run holding its own stage reader starts in the call that answered."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.hooks.tests.test_submit_engine_ask_mint_or_refuse import RUN_ID, _decision, _mint
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

pytestmark = pytest.mark.complete

repo = real.repo
SESSION = "sess-real-emit"
SIBLING = "ask-20261102T200003-6712f2"
RUN_REL = f"{RUN_DIR_ROOT}/{RUN_ID}{RUN_SCRIPT_SUFFIX}"


def _under(gate: "run_token.WriteGate", fn) -> None:
    reset = run_token.WRITE_GATE.set(gate)
    try:
        fn()
    finally:
        run_token.WRITE_GATE.reset(reset)


def _sibling_mints(root: Path) -> None:
    """The same session's other submission publishing its run while this call's emit is in flight: its thread
    runs under its own gate, never this call's."""

    def work() -> None:
        run_token.WRITE_GATE.set(run_token.WriteGate())
        _mint(root, script=True, run_id=SIBLING)

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()


def test_a_gate_records_the_run_ids_it_committed_and_none_it_was_cancelled_before(repo):
    gate = run_token.WriteGate()
    _under(gate, lambda: _mint(repo, script=False))
    assert gate.published_ids() == [RUN_ID]
    gate.published_ids().append("not-recorded")
    assert gate.published_ids() == [RUN_ID]

    cancelled = run_token.WriteGate()
    cancelled.cancel()
    with pytest.raises(run_token.RecordWriteCancelled):
        _under(cancelled, lambda: run_token.mint(repo, SIBLING, f"{RUN_DIR_ROOT}/{SIBLING}.workflow.mjs", session_id=SESSION))
    assert cancelled.published_ids() == []


def test_own_run_ids_are_the_reported_and_the_gate_published_never_a_session_match(repo):
    first, second, current = run_token.WriteGate(), run_token.WriteGate(), run_token.WriteGate()
    _under(first, lambda: _mint(repo, script=False))
    _under(second, lambda: _mint(repo, script=False, run_id="ask-20261102T200004-aaaaaa"))
    _under(current, lambda: _mint(repo, script=False, run_id="ask-20261102T200005-bbbbbb"))
    _mint(repo, script=False, run_id=SIBLING)  # same session, no gate of this call published it
    call = {"minted": ["ask-20261102T200006-cccccc"], "gate": first, "gates": [second], "session": SESSION}

    assert mod._own_run_ids(call) == {RUN_ID, "ask-20261102T200004-aaaaaa", "ask-20261102T200006-cccccc"}
    assert mod._own_run_ids(call, current) == {
        RUN_ID, "ask-20261102T200004-aaaaaa", "ask-20261102T200005-bbbbbb", "ask-20261102T200006-cccccc",
    }
    assert mod._own_run_ids(None, current) == {"ask-20261102T200005-bbbbbb"}  # no call: the emit's own gate alone
    assert mod._own_run_ids(None) == set()


def test_an_overrun_names_its_own_run_and_never_the_same_sessions_sibling_run(repo, monkeypatch):
    """The sizing call overran, claimed its sibling's premint through the shared session and started it
    (defer-90bcfbf785cf carried 6712f2 for the run it never minted)."""
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    release = threading.Event()

    def emit(params, r):
        _sibling_mints(r)
        _mint(r, script=True)
        release.wait(30)
        return {}

    try:
        env = mod.evaluate(real._payload(repo, {"ask": "build the thing", "source": "relayed"}), emit=emit)
    finally:
        release.set()
    assert _decision(env) == "allow", env
    assert SIBLING not in json.dumps(env), env
    assert RUN_ID in env["hookSpecificOutput"]["additionalContext"]
    started = Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"]).read_text(encoding="utf-8")
    assert SIBLING not in started and RUN_ID in started


def test_an_overrun_with_only_a_sibling_run_standing_names_no_run(repo, monkeypatch):
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "1.0")
    release = threading.Event()

    def emit(params, r):
        _sibling_mints(r)
        release.wait(30)
        return {}

    try:
        env = mod.evaluate(real._payload(repo, {"ask": "build the thing", "source": "relayed"}), emit=emit)
    finally:
        release.set()
    assert SIBLING not in json.dumps(env), env


def test_the_emit_thread_carries_the_calls_write_gate(repo):
    seen: list = []

    def emit(params, r):
        seen.append(run_token.WRITE_GATE.get())
        return {}

    mod.evaluate(real._payload(repo, {"ask": "build the thing", "source": "relayed"}), emit=emit)
    assert seen and seen[0] is not None


def _with_reader(root: Path) -> None:
    """A minted run whose script reads its stage through `workflow()`, as an emit without `launcher_child` leaves it."""
    _mint(root, script=True)
    reader = root / "scratch" / "stage-readers" / "reader.js"
    reader.parent.mkdir(parents=True, exist_ok=True)
    reader.write_text("return { sidecar: true };\n", encoding="utf-8")
    (root / RUN_REL).write_text(
        "export const meta = {}\n"
        f"const read = await workflow({{ scriptPath: {json.dumps(reader.as_posix())} }});\n"
        "return { stage: 'done', read, args };\n",
        encoding="utf-8",
    )


def test_a_preminted_run_holding_its_own_reader_starts_in_this_call(repo):
    _with_reader(repo)
    env = mod._premint_deferred_envelope(repo, {"ask": "build the thing", "session_id": SESSION}, RUN_ID)
    assert _decision(env) == "allow", env
    updated = env["hookSpecificOutput"]["updatedInput"]
    assert updated["scriptPath"] == str(repo / RUN_REL) and updated["args"]["repoRoot"] == repo.as_posix()
    assert not list((repo / "scratch" / "warp").glob("defer-*.workflow.mjs"))  # no script returning start_handoff


def test_a_preminted_run_with_no_reader_still_rides_the_deferred_emit(repo):
    _mint(repo, script=True)
    (repo / RUN_REL).write_text("export const meta = {}\nreturn { stage: 'done', args };\n", encoding="utf-8")
    env = mod._premint_deferred_envelope(repo, {"ask": "build the thing", "session_id": SESSION}, RUN_ID)
    assert Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"]).name.startswith("defer-")

    fresh = "ask-20261102T200007-dddddd"  # no script on disk: nothing is read before the answer
    env = mod._premint_deferred_envelope(repo, {"ask": "build the thing", "session_id": SESSION}, fresh)
    assert Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"]).name.startswith("defer-")


def test_the_reply_that_rides_a_start_script_says_a_reader_run_returns_start_handoff(repo):
    _mint(repo, script=False)  # minted, no script on disk: the start script is the only way to start it
    env = mod._minted_start_envelope(repo, [RUN_ID], time.monotonic() + 1.0)
    assert _decision(env) == "allow", env
    reason = env["hookSpecificOutput"]["permissionDecisionReason"]
    context = env["hookSpecificOutput"]["additionalContext"]
    assert "start_handoff" in context and "Workflow({scriptPath: script_path, args: fire_args})" in context
    assert RUN_ID in context or RUN_ID in reason
