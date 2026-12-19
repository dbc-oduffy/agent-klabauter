"""The submit evaluate answers inside the door's budget: no emit leg over 500ms and the answer within 500ms of process time.

Drives `hooks.submit_engine_ask.evaluate` at default arguments through the real `dispatch.emit` on a tmp repo. The emit
composes the whole script, which costs about a second, so the hook answers with the minted run's receipt once the run
token is published and the emit finishes in the detached hand-off.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.hooks.tests.test_submit_engine_ask_real_emit import repo  # noqa: F401 -- fixture

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BRIGHTLINE_S = 0.5
_REFUSAL_MARKER = "nothing was taken"


@pytest.fixture(scope="module", autouse=True)
def _warm_engine_imports() -> None:
    """The hook runs in the warm engine, which has the receipt and compose modules loaded; a first import is not the hook's cost."""
    import coordinator_core.ops.dispatch_emit.ask_compose  # noqa: F401
    import coordinator_core.ops.dispatch_emit.emission_receipt  # noqa: F401
    import coordinator_core.ops.workflow_fire.native_route  # noqa: F401
    import coordinator_core.ops.workflow_fire.receipt  # noqa: F401


def _answer(root: Path, args: dict, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, list, float, float, list]:
    """`(envelope, legs, process_s, wall_s, hand_offs)` of one default-argument evaluate."""
    legs: list = []
    hand_offs: list = []
    note_leg = mod._note_leg

    def record(name: str, started: float) -> None:
        legs.append((name, time.monotonic() - started))
        note_leg(name, started)

    monkeypatch.setattr(mod, "_note_leg", record)
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda r, p, run_id: hand_offs.append(run_id) or True)
    before = set(threading.enumerate())
    wall0, cpu0 = time.monotonic(), time.process_time()
    envelope = mod.evaluate(real._payload(root, args))
    cpu_s, wall_s = time.process_time() - cpu0, time.monotonic() - wall0
    for thread in set(threading.enumerate()) - before:  # the abandoned emit finishes before the tmp repo goes
        thread.join(30)
    return envelope, legs, cpu_s, wall_s, hand_offs


def _payloads(root: Path) -> dict:
    real._put_sizing(root)
    return {
        "asks-one": {"asks": [{"ask": "add the widget", "writes": ["a.py"]}], "source": "pm"},
        "raw-ask": {"ask": "add the widget", "source": "pm", "writes": ["a.py"]},
        "sizing": {"sizing": real.REL},
    }


@pytest.mark.parametrize("kind", ["asks-one", "raw-ask"])
def test_evaluate_answers_within_the_brightline_with_no_leg_over_it(repo, monkeypatch, kind):  # noqa: F811
    args = _payloads(repo)[kind]
    envelope, legs, process_s, wall_s, hand_offs = _answer(repo, args, monkeypatch)

    over = [(name, round(spent, 3)) for name, spent in legs if spent > _BRIGHTLINE_S]
    assert not over, f"a leg over {_BRIGHTLINE_S}s: {over}"
    assert process_s <= _BRIGHTLINE_S, f"process time {process_s:.3f}s, wall {wall_s:.3f}s, legs {legs}"
    assert wall_s <= _BRIGHTLINE_S, f"wall {wall_s:.3f}s"
    hso = envelope["hookSpecificOutput"]
    assert hso.get("permissionDecision") != "deny", envelope
    text = str(envelope)
    assert _REFUSAL_MARKER not in text, envelope
    assert len(hand_offs) == 1, hand_offs  # the emit finished outside the answer path
    assert hso["updatedInput"]["scriptPath"].endswith(".workflow.mjs") and hand_offs[0] in text, envelope


def test_a_sizing_emit_keeps_its_full_join_and_is_rewritten_in_place(repo, monkeypatch):  # noqa: F811
    """The other side of the decision: a sizing emit is never handed off at the answer-path window."""
    envelope, _, _, _, hand_offs = _answer(repo, _payloads(repo)["sizing"], monkeypatch)
    assert not hand_offs
    assert envelope["hookSpecificOutput"]["updatedInput"].get("args"), envelope


def test_the_halted_leg_is_inside_the_brightline(repo, monkeypatch):  # noqa: F811
    _, legs, _, _, _ = _answer(repo, _payloads(repo)["sizing"], monkeypatch)
    halted = [spent for name, spent in legs if name == "halted"]
    assert halted, legs
    assert max(halted) <= _BRIGHTLINE_S


def test_an_emit_that_has_published_no_token_keeps_its_full_join(repo, monkeypatch):  # noqa: F811
    """The other side of the decision: with no run minted the join runs on, so a slow emit still answers with its script."""
    release = threading.Event()

    def slow_emit(params: dict, root: Path) -> dict:
        release.wait(5)
        return {"path": "", "ok": False, "error": "slow"}

    threading.Timer(mod._EMIT_ANSWER_PATH_S + 0.3, release.set).start()
    started = time.monotonic()
    result = mod._emit_within_budget(slow_emit, {"session_id": ""}, repo)
    assert time.monotonic() - started >= mod._EMIT_ANSWER_PATH_S + 0.25
    assert result["error"] == "slow"
