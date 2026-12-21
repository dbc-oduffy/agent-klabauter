"""A run reaching its commit stage after a resume or refire holds a live run token for that commit.

Diagnosis (reproduced through `op._dispatch_emit`): a fresh refire id, a rebound halted id and a
halted call's claim-and-release all leave a redeemable token. The state that kills a token is a
SECOND emit of a run id that is already minted and running (a deferred or resume launcher script
re-running its emit leg, or a resume submitted onto the same id): the ask arm's `mint` retired the
record the running script's token digest names, so its commit stage was refused as "does not match a
live, unspent token". The ask mint site now passes `carry_prior=True`: the replaced digests stay
admitted on the new record (one record, so still one landed commit), and a spent receipt answers a
repeat call from either token. A plain `mint` still retires every earlier token.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import op, run_token
from coordinator_core.ops.dispatch_emit.tests.test_refire_inherits_halted_base import (  # noqa: F401
    ASK,
    REL,
    WARP,
    _halt,
    composed,
    repo,
)
from pathlib import Path

pytestmark = pytest.mark.complete

LANDED = {"sha": "d" * 40, "rows": ["C1"], "paths": []}


def _emit(repo, *, launcher_child: bool = False, **extra):
    params = {"ask": True, "sizing_path": REL, **extra}
    if launcher_child:
        params["launcher_child"] = True
    reply = op._dispatch_emit(params, repo_root=repo)
    script = f"scratch/warp/{reply['run_id']}.workflow.mjs"
    token = reply["fire_args"].get("runToken") or run_token.escrowed(repo, reply["run_id"])
    return reply, script, token


def _halted_call(repo, run_id, token, script) -> None:
    """A halted run's record-only landing: claim the token, then release it back to live."""
    assert run_token.redeem(repo, run_id, token, script)
    assert run_token.release(repo, run_id, token, script)


@pytest.mark.parametrize("launcher_child", [False, True])
def test_rebound_resume_after_a_halted_call_holds_a_live_token(repo, composed, launcher_child) -> None:
    _halt(repo, WARP, "a" * 40)
    first, script, token = _emit(repo, launcher_child=launcher_child)
    assert first["run_id"] == WARP
    _halted_call(repo, WARP, token, script)
    _halt(repo, WARP, "a" * 40)
    again, script2, token2 = _emit(repo, launcher_child=launcher_child)
    assert again["run_id"] == WARP and token2 and token2 != token
    assert run_token.redeem(repo, WARP, token2, script2)


@pytest.mark.parametrize("launcher_child", [False, True])
def test_refire_onto_a_fresh_run_holds_a_live_token(repo, composed, launcher_child) -> None:
    _halt(repo, ASK, "a" * 40)
    reply, script, token = _emit(repo, launcher_child=launcher_child)
    assert reply["run_id"] != ASK
    assert token and run_token.admits(repo, reply["run_id"], token, script)
    assert run_token.redeem(repo, reply["run_id"], token, script)


@pytest.mark.parametrize("launcher_child", [False, True])
def test_a_refire_of_a_halted_running_id_keeps_the_halted_launchers_token_until_one_commits(repo, composed, launcher_child) -> None:
    _halt(repo, WARP, "a" * 40)
    first, script, token1 = _emit(repo, launcher_child=launcher_child)
    assert first["run_id"] == WARP
    _halt(repo, WARP, "a" * 40)
    second, _script, token2 = _emit(repo, launcher_child=launcher_child)
    assert second["run_id"] == WARP and token1 != token2
    assert run_token.redeem(repo, WARP, token1, script)
    assert not run_token.redeem(repo, WARP, token2, script)


def test_the_newer_token_also_redeems_after_a_second_emit(repo, composed) -> None:
    _halt(repo, WARP, "a" * 40)
    _first, script, token1 = _emit(repo)
    _halt(repo, WARP, "a" * 40)
    _second, _script, token2 = _emit(repo)
    assert run_token.redeem(repo, WARP, token2, script)
    assert not run_token.redeem(repo, WARP, token1, script)


def test_one_commit_lands_for_two_carried_tokens_and_both_answer_the_repeat_call(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    token1 = run_token.mint(tmp_path, "ask-1", "a.mjs", carry_prior=True)
    token2 = run_token.mint(tmp_path, "ask-1", "a.mjs", carry_prior=True)
    assert run_token.redeem(tmp_path, "ask-1", token1, "a.mjs")
    run_token.consume(tmp_path, "ask-1", landed=LANDED)
    assert not run_token.redeem(tmp_path, "ask-1", token2, "a.mjs")
    assert run_token.spent_receipt(tmp_path, "ask-1", token1, "a.mjs") == LANDED
    assert run_token.spent_receipt(tmp_path, "ask-1", token2, "a.mjs") == LANDED


def test_a_carried_token_does_not_admit_another_script(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    token1 = run_token.mint(tmp_path, "ask-1", "a.mjs", carry_prior=True)
    run_token.mint(tmp_path, "ask-1", "a.mjs", carry_prior=True)
    assert run_token.admits(tmp_path, "ask-1", token1, "a.mjs")
    assert not run_token.admits(tmp_path, "ask-1", token1, "other.mjs")


def _gone_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    return proc.pid


def test_a_different_live_launcher_is_refused_and_the_holders_token_stays_admitted(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    holder = run_token.mint(tmp_path, "ask-1", "a.mjs", launcher_pid=os.getppid())
    with pytest.raises(run_token.RunInFlight) as raised:
        run_token.mint(tmp_path, "ask-1", "a.mjs", carry_prior=True, session_id="s2")
    assert raised.value.holder_pid == os.getppid() and raised.value.run_id == "ask-1"
    assert not isinstance(raised.value, ValueError)
    assert run_token.admits(tmp_path, "ask-1", holder, "a.mjs")


def test_the_holders_own_reemit_carries_its_token(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    first = run_token.mint(tmp_path, "ask-1", "a.mjs")
    second = run_token.mint(tmp_path, "ask-1", "a.mjs", carry_prior=True)
    assert run_token.admits(tmp_path, "ask-1", first, "a.mjs")
    assert run_token.admits(tmp_path, "ask-1", second, "a.mjs")


def test_a_dead_launchers_run_is_taken_over(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    run_token.mint(tmp_path, "ask-1", "a.mjs", launcher_pid=_gone_pid())
    taken = run_token.mint(tmp_path, "ask-1", "a.mjs", carry_prior=True)
    assert run_token.admits(tmp_path, "ask-1", taken, "a.mjs")


def test_a_plain_remint_over_a_live_other_launcher_is_not_refused(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    run_token.mint(tmp_path, "ask-1", "a.mjs", launcher_pid=os.getppid())
    assert run_token.mint(tmp_path, "ask-1", "a.mjs")


def test_a_halted_runs_refire_still_admits_the_halted_launchers_token(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    (tmp_path / ".git").mkdir()
    old = run_token.mint(tmp_path, "ask-1", "a.mjs", launcher_pid=os.getppid())
    assert run_token.admits(tmp_path, "ask-1", old, "a.mjs")
    rd = record_dir(tmp_path, "ask-1")
    rd.mkdir(parents=True, exist_ok=True)
    halted_run.write_halt_marker(rd, halted="wall_timeout", sizing_rel=None, reason="wall")
    assert not run_token.admits(tmp_path, "ask-1", old, "a.mjs")
    fresh = run_token.mint(tmp_path, "ask-1", "a.mjs", carry_prior=True)
    halted_run.mark_resumed(rd)
    assert run_token.admits(tmp_path, "ask-1", fresh, "a.mjs")
    assert run_token.admits(tmp_path, "ask-1", old, "a.mjs")


def test_a_plain_remint_still_retires_the_earlier_token(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    first = run_token.mint(tmp_path, "ask-1", "a.mjs")
    second = run_token.mint(tmp_path, "ask-1", "a.mjs")
    assert not run_token.admits(tmp_path, "ask-1", first, "a.mjs")
    assert run_token.admits(tmp_path, "ask-1", second, "a.mjs")


def test_carry_prior_across_a_different_script_admits_each_token_for_its_own_script_only(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    first = run_token.mint(tmp_path, "ask-1", "a.mjs")
    second = run_token.mint(tmp_path, "ask-1", "b.mjs", carry_prior=True)
    assert run_token.admits(tmp_path, "ask-1", first, "a.mjs")
    assert not run_token.admits(tmp_path, "ask-1", first, "b.mjs")
    assert run_token.admits(tmp_path, "ask-1", second, "b.mjs")
    assert not run_token.admits(tmp_path, "ask-1", second, "a.mjs")


def test_carried_digests_are_bounded(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    tokens = [run_token.mint(tmp_path, "ask-1", "a.mjs", carry_prior=True) for _ in range(run_token.MAX_PRIOR + 3)]
    assert run_token.admits(tmp_path, "ask-1", tokens[-1], "a.mjs")
    assert run_token.admits(tmp_path, "ask-1", tokens[-1 - run_token.MAX_PRIOR], "a.mjs")
    assert not run_token.admits(tmp_path, "ask-1", tokens[0], "a.mjs")


def _halt_marker(tmp_path: Path, halted: str) -> Path:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rd = record_dir(tmp_path, "ask-1")
    rd.mkdir(parents=True, exist_ok=True)
    halted_run.write_halt_marker(rd, halted=halted, sizing_rel=None, reason="r")
    return rd


@pytest.mark.parametrize("stage", ["minted", "staged", "executing"])
def test_a_further_stage_over_a_wall_timeout_halt_raises_and_the_best_effort_stamp_does_not_swallow_it(
    tmp_path: Path, stage,
) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import RunHalted, stamp_run_stage_at, write_run_stage_at

    rd = _halt_marker(tmp_path, "wall_timeout")
    with pytest.raises(RunHalted):
        write_run_stage_at(rd, stage)
    with pytest.raises(RunHalted):
        stamp_run_stage_at(rd, stage)


def test_the_halt_stamp_itself_and_a_resumed_marker_still_stamp(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, write_run_stage_at

    rd = _halt_marker(tmp_path, "wall_timeout")
    write_run_stage_at(rd, "halted")
    halted_run.mark_resumed(rd)
    write_run_stage_at(rd, "staged")
    assert read_run_stage(tmp_path, "ask-1")["stage"] == "staged"


def test_a_stage_over_another_halt_reason_is_not_refused(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    rd = _halt_marker(tmp_path, "staged_stall")
    write_run_stage_at(rd, "staged")


_RUN = "warp-2026-12-10-demo-20261210T120000-abc123"
_OTHER = "warp-2026-12-10-demo-20261210T120000-fed987"


def _scratch(run_id: str) -> str:
    return f"scratch/warp/{run_id}.workflow.mjs"


def _resume(run_id: str) -> str:
    return f"state/warp/{run_id}/resume-script.workflow.mjs"


def test_redeem_admits_the_resume_script_spelling_of_a_scratch_script_record(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    token = run_token.mint(tmp_path, _RUN, _scratch(_RUN))
    assert run_token.redeem(tmp_path, _RUN, token, _resume(_RUN))


def test_redeem_admits_the_scratch_spelling_of_a_resume_script_record(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    token = run_token.mint(tmp_path, _RUN, _resume(_RUN))
    assert run_token.redeem(tmp_path, _RUN, token, _scratch(_RUN))


def test_redeem_refuses_another_runs_script_or_a_third_path(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    token = run_token.mint(tmp_path, _RUN, _scratch(_RUN))
    assert not run_token.redeem(tmp_path, _RUN, token, _resume(_OTHER))
    assert not run_token.redeem(tmp_path, _RUN, token, _scratch(_OTHER))
    assert not run_token.redeem(tmp_path, _RUN, token, "scratch/warp/other.workflow.mjs")
    assert not run_token.redeem(tmp_path, _RUN, "0" * 32, _resume(_RUN))
