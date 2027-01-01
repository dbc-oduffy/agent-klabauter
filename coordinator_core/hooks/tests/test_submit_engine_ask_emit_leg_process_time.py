"""The submit evaluate answers in place with the run's script, inside the 500ms process-time bar.

Drives `hooks.submit_engine_ask.evaluate` at default arguments through the real `dispatch.emit` on a tmp repo. The hook
joins the emit for the full emit budget, so no detached hand-off starts. The bar is process time, never wall clock
(DR-344): the answer's wall is not asserted, and the per-leg check skips `emit`, whose wall follows peer load.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.hooks.tests.test_submit_engine_ask_real_emit import repo  # noqa: F401 -- fixture
from coordinator_core.ops.dispatch_emit import run_token

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BRIGHTLINE_S = 0.5


@pytest.fixture(scope="module", autouse=True)
def _warm_engine_imports() -> None:
    """The hook runs in the warm engine, which has the receipt and compose modules loaded; a first import is not the hook's cost."""
    import coordinator_core.ops.dispatch_emit.ask_compose  # noqa: F401
    import coordinator_core.ops.dispatch_emit.emission_receipt  # noqa: F401
    import coordinator_core.ops.workflow_fire.native_route  # noqa: F401
    import coordinator_core.ops.workflow_fire.receipt  # noqa: F401


def _answer(root: Path, args: dict, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, list, float, list]:
    """`(envelope, legs, process_s, hand_offs)` of one default-argument evaluate."""
    legs: list = []
    hand_offs: list = []
    note_leg = mod._note_leg

    def record(name: str, started: float) -> None:
        legs.append((name, time.monotonic() - started))
        note_leg(name, started)

    monkeypatch.setattr(mod, "_note_leg", record)
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda r, p, run_id: hand_offs.append(run_id) or True)
    before = set(threading.enumerate())
    cpu0 = time.process_time()
    envelope = mod.evaluate(real._payload(root, args))
    cpu_s = time.process_time() - cpu0
    for thread in set(threading.enumerate()) - before:  # any abandoned emit finishes before the tmp repo goes
        thread.join(30)
    return envelope, legs, cpu_s, hand_offs


def _payloads(root: Path) -> dict:
    real._put_sizing(root)
    return {
        "asks-one": {"asks": [{"ask": "add the widget", "writes": ["a.py"]}], "source": "pm"},
        "raw-ask": {"ask": "add the widget", "source": "pm", "writes": ["a.py"]},
        "sizing": {"sizing": real.REL},
    }


@pytest.mark.parametrize("kind", ["asks-one", "raw-ask"])
def test_evaluate_answers_in_place_with_the_run_script_and_no_hand_off(repo, monkeypatch, kind):  # noqa: F811
    envelope, _, _, hand_offs = _answer(repo, _payloads(repo)[kind], monkeypatch)

    assert hand_offs == [], hand_offs
    hso = envelope["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", envelope
    script = Path(hso["updatedInput"]["scriptPath"])
    assert script.is_file() and not script.name.startswith("minted-notice-"), envelope
    assert hso["updatedInput"].get("args"), envelope


@pytest.mark.parametrize("kind", ["asks-one", "raw-ask"])
def test_evaluate_is_inside_the_process_time_brightline(repo, monkeypatch, kind):  # noqa: F811
    _, legs, process_s, _ = _answer(repo, _payloads(repo)[kind], monkeypatch)

    over = [(name, round(spent, 3)) for name, spent in legs if name != "emit" and spent > _BRIGHTLINE_S]
    assert not over, f"a leg over {_BRIGHTLINE_S}s: {over}"
    assert process_s <= _BRIGHTLINE_S, f"process time {process_s:.3f}s, legs {legs}"


def test_a_sizing_mints_in_the_hook_and_hands_its_emit_off_once(repo, monkeypatch):  # noqa: F811
    """A sizing's mint keeps its full join and names its run; the emit is the child's."""
    envelope, _, _, hand_offs = _answer(repo, _payloads(repo)["sizing"], monkeypatch)
    assert len(hand_offs) == 1, hand_offs
    script = envelope["hookSpecificOutput"]["updatedInput"]["scriptPath"]
    assert "minted-notice-" in script and hand_offs[0] in str(envelope), envelope


def test_the_halted_leg_is_inside_the_brightline(repo, monkeypatch):  # noqa: F811
    _, legs, _, _ = _answer(repo, _payloads(repo)["sizing"], monkeypatch)
    halted = [spent for name, spent in legs if name == "halted"]
    assert halted, legs
    assert max(halted) <= _BRIGHTLINE_S


def test_a_slow_emit_that_published_a_token_is_joined_and_returned(repo):  # noqa: F811
    """A published run token does not end the join early: the emit's own result comes back, with no overrun raised."""
    run_id = "ask-20261029T200000-e3414a"

    def slow_emit(params: dict, root: Path) -> dict:
        run_token.mint(root, run_id, f"scratch/warp/{run_id}.workflow.mjs")
        time.sleep(0.7)
        return {"ok": True, "run_id": run_id}

    started = time.monotonic()
    result = mod._emit_within_budget(slow_emit, {"session_id": ""}, repo)
    assert time.monotonic() - started >= 0.7
    assert result == {"ok": True, "run_id": run_id}
