"""A delayed mailbox start cannot override the run owner's hold."""
import json

import pytest

from coordinator_core.ops import run_hold_op
from coordinator_core.ops.dispatch_emit import auto_resume_gate, minted_run, run_hold, run_token
from coordinator_core.ops.dispatch_emit.tests.test_minted_run import RUN, _call, _repo


def _clear(root, who, **extra):
    return run_hold_op._handler({"run_id": RUN, "session_id": who, "clear": True, **extra}, root)


def _held(root, broken):
    rd = _repo(root)
    if broken:
        (rd / "held.json").write_bytes(b"{")
    else:
        run_hold.write_hold(rd, run_hold.HeldRun("holder", "pm-fixture", "release"))
    return rd


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("action,extra", [
    ("start", {}), ("start", {"initial_only": True}), ("start", {"dry_run": True}),
    ("recompose", {}), ("refresh", {}),
])
def test_run_hold_wins_before_dispatch_or_recompose(tmp_path, broken, action, extra):
    rd = _held(tmp_path, broken)
    before = (rd / "run-stage.json").read_bytes()
    out = _call(tmp_path, action, **extra)
    assert not out["ok"] and not out.get("fire_args") and not out.get("script_path")
    assert all(word in out["refusal"] for word in ("held.json", "run.hold", "clear", "continue_held", RUN))
    assert not run_token.escrowed(tmp_path, RUN)
    assert (rd / "run-stage.json").read_bytes() == before
    assert (rd / "held.json").is_file()


@pytest.mark.parametrize("broken", [False, True])
def test_exact_clear_releases_the_block_and_an_explicit_start_works(tmp_path, broken):
    rd = _held(tmp_path, broken)
    for extra in ({}, {"continue_held": "different"}):
        assert _clear(tmp_path, "other", **extra)["state"] == "held_by_other"
        assert (rd / "held.json").is_file()
        assert not minted_run.start_args(tmp_path, RUN, wait=False)["ok"]
    out = _clear(tmp_path, "other", continue_held=RUN)
    assert out["state"] == "cleared"
    assert not (rd / "held.json").exists()
    assert _call(tmp_path, "start")["ok"]


def test_holder_can_still_clear_their_own_hold(tmp_path):
    _held(tmp_path, False)
    assert _clear(tmp_path, "holder")["state"] == "cleared"
    assert _call(tmp_path, "start")["ok"]


def test_only_the_automatic_recovery_hold_allows_an_explicit_start(tmp_path):
    _repo(tmp_path)
    gate = tmp_path.joinpath(*auto_resume_gate.HOLD_MARKER_PARTS)
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("hold", encoding="utf-8")
    assert auto_resume_gate.held(tmp_path, RUN)
    assert _call(tmp_path, "start")["ok"]
    assert gate.exists()


@pytest.mark.parametrize("kind", ["closed", "landed", "superseded", "cancelled"])
def test_late_start_after_the_run_ended(tmp_path, kind):
    rd = _repo(tmp_path, stage="landed" if kind == "landed" else "halted")
    if kind != "landed":
        (rd / "halted.json").write_text(json.dumps({
            "status": kind if kind != "cancelled" else "halted", "halted": kind,
        }), encoding="utf-8")
    out = _call(tmp_path, "start")
    assert not out["ok"] and not out.get("fire_args") and not out.get("script_path")
    assert not run_token.escrowed(tmp_path, RUN)
