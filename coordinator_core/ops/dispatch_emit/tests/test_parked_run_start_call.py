"""The call a parked run's messages name is the call that starts it: each named call is parsed out and run."""

from __future__ import annotations

import calendar
import json
import os
import re
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    halt_pauses, halt_resume_build, halt_resume_record, halted_run, minted_run, op, run_token, stage_wait, stage_wait_status,
)
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, record_dir, stamp_run_stage_at
from coordinator_core.ops.dispatch_emit.tests import _stranded_run_fixture as fixture

RUN = fixture.RUN
BLOCKER = "ask-blocker-1"
OPS = {
    minted_run.OP_NAME: minted_run._handler,
    halt_pauses.RESUME_PAUSED_OP: halt_pauses._resume_paused_handler,
}


@pytest.fixture(autouse=True)
def _stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)

    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})


def _parked(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A run parked behind `BLOCKER`, past stage minted, with a sizing."""
    (root / ".git").mkdir()
    fixture._seed_sizing(root)
    monkeypatch.chdir(root)
    rd = record_dir(root, RUN)
    halted_run.write_halt_marker(rd, halted=HALT_PARKED, sizing_rel=fixture.REL, waits_on=[BLOCKER])
    (rd / "run-stage.json").write_text(json.dumps({"stage": "halted"}), encoding="utf-8")
    return rd


def _run_named(text: str, root: Path) -> "tuple[str, dict]":
    """Run the one call `text` names; return its op and reply."""
    named = re.findall(r"(dispatch\.(?:resume_paused|minted_run))(?: '| )(\{[^{}]*\})", text)
    assert len(named) == 1, text
    op, args = named[0]
    return op, OPS[op](json.loads(args), root)


def test_the_parked_marker_detail_names_a_call_that_is_accepted(tmp_path, monkeypatch):
    rd = _parked(tmp_path, monkeypatch)
    detail = json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))["next_action"]["detail"]
    assert BLOCKER in detail and "dispatch.stage_wait_status" in detail

    op, reply = _run_named(detail, tmp_path)

    assert op == halt_pauses.RESUME_PAUSED_OP
    assert reply["exit_code"] == 0, reply
    assert reply["run_id"] == RUN


def test_the_past_minted_refusal_of_a_parked_run_names_a_call_that_is_accepted(tmp_path, monkeypatch):
    _parked(tmp_path, monkeypatch)
    refused = minted_run._handler({"run_id": RUN, "action": "start"}, tmp_path)
    assert refused["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED), refused

    op, reply = _run_named(refused["refusal"], tmp_path)

    assert op == halt_pauses.RESUME_PAUSED_OP
    assert reply["exit_code"] == 0, reply
    assert reply["run_id"] == RUN


def test_a_resume_handed_out_but_not_launched_does_not_read_resumed(tmp_path, monkeypatch):
    _parked(tmp_path, monkeypatch)
    monkeypatch.setattr(stage_wait_status, "_verdict", lambda root, blocker: ("cleared", None))
    stage_wait.park(tmp_path, RUN, [BLOCKER], [])
    stage_wait._write(stage_wait._path(tmp_path, RUN), {**stage_wait.read(tmp_path, RUN), "started": True})
    assert OPS[halt_pauses.RESUME_PAUSED_OP]({"run_id": RUN}, tmp_path)["exit_code"] == 0
    _age_handout(record_dir(tmp_path, RUN))

    reply = stage_wait_status.stage_wait_status({"run_id": RUN}, tmp_path)

    assert (reply["status"], reply["resumed_by"]) == ("waiting", None), reply
    assert reply["start_call"] == halt_pauses.resume_command_for(RUN)


def _age_handout(rd: Path, seconds: float = halt_resume_record.HANDOUT_WINDOW_S + 1) -> None:
    path = halt_resume_record.handout_path(rd)
    if path.exists():
        held = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**held, "at": held["at"] - seconds}), encoding="utf-8")


def _age(rd: Path, seconds: float) -> None:
    """Move every time the run's records carry `seconds` into the past."""
    path = rd / "run-stage.json"
    stage = json.loads(path.read_text(encoding="utf-8"))
    for key in ("resumed_at", "last_activity_at", "staged_at"):
        if key in stage:
            then = calendar.timegm(time.strptime(stage[key], "%Y-%m-%dT%H:%M:%SZ")) - seconds
            stage[key] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(then))
    path.write_text(json.dumps(stage), encoding="utf-8")
    asked = halted_run._resume_requested_at(rd)
    if asked is not None:
        (rd / halted_run.RESUME_REQUESTED_FILE).write_text(repr(asked - seconds), encoding="ascii")
    _age_handout(rd, seconds)
    marker = rd / halted_run.HALTED_FILE
    os.utime(marker, (marker.stat().st_mtime - seconds,) * 2)


def _woken(root: Path, monkeypatch) -> Path:
    rd = _parked(root, monkeypatch)
    monkeypatch.setattr(stage_wait_status, "_verdict", lambda _root, blocker: ("cleared", None))
    stage_wait.park(root, RUN, [BLOCKER], [])
    stage_wait._write(stage_wait._path(root, RUN), {**stage_wait.read(root, RUN), "started": True})
    return rd


def _hand_out(root: Path) -> dict:
    reply = OPS[halt_pauses.RESUME_PAUSED_OP]({"run_id": RUN}, root)
    assert reply["exit_code"] == 0, reply
    return reply


def _first_stamp(rd: Path) -> None:
    """The launched script's first stage stamp, two seconds after its command was handed out."""
    _age(rd, 2)
    stamp_run_stage_at(rd, "staged")


def _status(root: Path) -> tuple:
    reply = stage_wait_status.stage_wait_status({"run_id": RUN}, root)
    return reply["status"], reply.get("start_call")


WORKING = ("resumed", None)
HANDED_OUT = ("waiting", None)
OWED = ("waiting", halt_pauses.resume_command_for(RUN))


def test_a_workflow_launch_with_the_marker_still_halted_is_never_offered_a_second_start(tmp_path, monkeypatch):
    rd = _woken(tmp_path, monkeypatch)
    _hand_out(tmp_path)
    assert _status(tmp_path) == HANDED_OUT
    _age_handout(rd)
    assert _status(tmp_path) == OWED
    _first_stamp(rd)

    assert _status(tmp_path) == WORKING


def test_a_launch_superseded_late_stays_running_while_its_worker_is_quiet_past_its_token(tmp_path, monkeypatch):
    rd = _woken(tmp_path, monkeypatch)
    _hand_out(tmp_path)
    _first_stamp(rd)
    assert halted_run.supersede_if_resume_fire_live(tmp_path, RUN)
    monkeypatch.setattr(run_token, "TTL_SECONDS", 0)
    _age(rd, 3600)

    assert _status(tmp_path) == WORKING


@pytest.mark.parametrize("flip", [halted_run.mark_resumed, halted_run.mark_resumed_executing])
def test_a_resumed_marker_with_no_open_request_is_never_offered_a_start(tmp_path, monkeypatch, flip):
    rd = _woken(tmp_path, monkeypatch)
    assert flip(rd)
    stamp_run_stage_at(rd, "staged")
    _age(rd, 3600)

    assert _status(tmp_path) == WORKING


@pytest.mark.parametrize("settle", ["claimed", "released", "landed"])
def test_a_redeemed_run_token_is_proof_of_a_launch(tmp_path, monkeypatch, settle):
    rd = _woken(tmp_path, monkeypatch)
    out = _hand_out(tmp_path)
    _age_handout(rd)
    held = (tmp_path, RUN, out["fire_args"]["runToken"], Path(out["script_path"]).relative_to(tmp_path).as_posix())
    assert _status(tmp_path) == OWED
    assert run_token.redeem(*held)
    if settle == "released":
        assert run_token.release(*held)
    elif settle == "landed":
        run_token.consume(tmp_path, RUN, landed={"sha": "a" * 40})

    assert _status(tmp_path) == WORKING


def test_a_wall_halt_flipped_by_its_resume_call_is_owed_a_start_until_it_launches(tmp_path, monkeypatch):
    rd = _woken(tmp_path, monkeypatch)
    halted_run.write_halt_marker(rd, halted="wall_timeout", sizing_rel=fixture.REL)
    _hand_out(tmp_path)
    assert halted_run.read_strict(rd)["status"] == halted_run.STATUS_RESUMED
    _age(rd, 3600)
    assert _status(tmp_path) == OWED
    stamp_run_stage_at(rd, "staged")
    _age(rd, 3600)
    monkeypatch.setattr(run_token, "TTL_SECONDS", 0)

    assert _status(tmp_path) == WORKING


def test_a_minted_run_whose_token_was_redeemed_is_not_offered_a_start(tmp_path, monkeypatch):
    rd = _woken(tmp_path, monkeypatch)
    (rd / halted_run.HALTED_FILE).unlink()
    (rd / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    script = "scratch/warp/run.workflow.mjs"
    token = run_token.mint(tmp_path, RUN, script)
    assert "dispatch.minted_run" in (_status(tmp_path)[1] or "")
    assert run_token.redeem(tmp_path, RUN, token, script)

    assert _status(tmp_path) == WORKING


def test_a_run_still_at_stage_minted_is_not_refused_past_minted(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    rd = record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    script = tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("// script\n", encoding="utf-8")

    reply = minted_run._handler({"run_id": RUN, "action": "start"}, tmp_path)

    assert reply["ok"] is True, reply
    assert reply["refusal"] is None


def _resume(root: Path, session: str, **extra) -> dict:
    return OPS[halt_pauses.RESUME_PAUSED_OP]({"run_id": RUN, "session_id": session, **extra}, root)


def test_a_call_handed_out_is_not_offered_until_the_window_ends_yet_an_asker_gets_it(tmp_path, monkeypatch):
    rd = _woken(tmp_path, monkeypatch)
    first = _resume(tmp_path, "sess-a")
    assert first["exit_code"] == 0 and "earlier_handout" not in first

    status = stage_wait_status.stage_wait_status({"run_id": RUN}, tmp_path)
    assert status["status"] == "waiting" and "start_call" not in status
    assert status["start_handed_out_at"] in status["note"] and status["start_offered_again_at"] in status["note"]

    second = _resume(tmp_path, "sess-b")
    assert second["exit_code"] == 0 and second["script_path"] == first["script_path"]
    assert second["earlier_handout"]["session"] == "sess-a"
    assert second["earlier_handout"]["at"] == status["start_handed_out_at"] and 0 <= second["earlier_handout"]["age_s"] < 60
    assert status["start_handed_out_at"] in second["note"] and "sess-a" in second["note"]

    _age_handout(rd)
    assert _status(tmp_path) == OWED
    assert "earlier_handout" not in _resume(tmp_path, "sess-b")


def test_a_minted_start_names_an_earlier_hand_out_and_is_not_offered_meanwhile(tmp_path, monkeypatch):
    rd = _woken(tmp_path, monkeypatch)
    (rd / halted_run.HALTED_FILE).unlink()
    (rd / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    script = tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// script\n", encoding="utf-8")
    start = lambda: OPS[minted_run.OP_NAME]({"run_id": RUN, "action": "start"}, tmp_path)  # noqa: E731
    first = start()
    assert first["ok"] and "earlier_handout" not in first
    assert _status(tmp_path) == HANDED_OUT

    second = start()
    assert second["ok"] and second["fire_args"] == first["fire_args"]
    assert second["earlier_handout"]["at"] in second["note"]
    _age_handout(rd)
    assert "dispatch.minted_run" in (_status(tmp_path)[1] or "")


def test_a_handed_out_run_replaced_by_a_successor_is_not_owed_a_start(tmp_path, monkeypatch):
    rd = _woken(tmp_path, monkeypatch)
    _hand_out(tmp_path)
    assert op._resume_halt_marker(tmp_path, "warp-successor", RUN, launched=False)
    _age(rd, 3600)

    assert not stage_wait_status._start_owed(tmp_path, RUN)
    assert _status(tmp_path)[1] is None


def test_a_first_stamp_in_the_second_of_the_request_counts_as_a_launch(tmp_path, monkeypatch):
    rd = _woken(tmp_path, monkeypatch)
    _hand_out(tmp_path)
    _age_handout(rd)
    stamp_run_stage_at(rd, "staged")
    stamp = json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))["last_activity_at"]
    at = calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")) + 0.9
    (rd / halted_run.RESUME_REQUESTED_FILE).write_text(repr(at), encoding="ascii")

    assert _status(tmp_path) == WORKING


@pytest.mark.parametrize("broken", ["{", "[]", "3", '{"at": "x"}', '{"at": null}', "directory", "parent-is-a-file", "future"])
def test_a_hand_out_record_that_cannot_be_read_or_written_never_stops_a_start(tmp_path, monkeypatch, broken):
    rd = _woken(tmp_path, monkeypatch)
    path = halt_resume_record.handout_path(rd)
    if broken == "parent-is-a-file":
        path.parent.parent.mkdir(parents=True, exist_ok=True)
        path.parent.write_text("", encoding="utf-8")
    else:
        path.parent.mkdir(parents=True)
        if broken == "directory":
            path.mkdir()
        else:
            path.write_text(json.dumps({"at": time.time() + 3600}) if broken == "future" else broken, encoding="utf-8")

    assert _status(tmp_path)[0] == "waiting"
    reply = _resume(tmp_path, "sess-a")
    assert reply["exit_code"] == 0 and "earlier_handout" not in reply


@pytest.mark.parametrize("end", [halted_run.mark_resumed, lambda rd: halted_run.mark_landed(rd, "a" * 40)])
def test_a_resumed_or_landed_run_keeps_no_hand_out_record(tmp_path, monkeypatch, end):
    rd = _woken(tmp_path, monkeypatch)
    _hand_out(tmp_path)
    assert halt_resume_record.handout_path(rd).is_file()
    assert end(rd)

    assert not halt_resume_record.handout_path(rd).exists()


@pytest.mark.parametrize("asker", ["sess-a", "sess-b"])
@pytest.mark.parametrize("landing", [False, True])
def test_asking_again_never_voids_the_token_of_the_first_start(tmp_path, monkeypatch, asker, landing):
    _woken(tmp_path, monkeypatch)
    out = _resume(tmp_path, "sess-a")
    held = (tmp_path, RUN, out["fire_args"]["runToken"], Path(out["script_path"]).relative_to(tmp_path).as_posix())
    claim = run_token.redeem_claim(*held) if landing else None

    assert _resume(tmp_path, asker)["exit_code"] == 0

    if landing:
        assert run_token.holds_claim(*held, claim)
    else:
        assert run_token.admits(*held)
        assert run_token.redeem(*held)
