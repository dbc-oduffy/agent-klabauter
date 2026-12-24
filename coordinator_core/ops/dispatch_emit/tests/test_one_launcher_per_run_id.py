"""Two launchers never execute one run id: a `carry_prior` mint over a live, unhalted holder raises
`RunInFlight`, `dispatch.emit` maps it to the typed `run-token-in-flight` refusal, a halted run's
refire retires the halted launcher's token, and the holder's own re-emit still carries its token."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, op, resume_gate, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_refire_inherits_halted_base import (  # noqa: F401
    REL,
    composed,
    repo,
)

SCRIPT = "a.mjs"
RUN = "ask-1"


def _other_live_pid() -> int:
    return os.getppid()


def _emit(repo, **extra):
    reply = op._dispatch_emit({"ask": True, "sizing_path": REL, **extra}, repo_root=repo)
    script = f"scratch/warp/{reply['run_id']}.workflow.mjs"
    token = reply["fire_args"].get("runToken") or run_token.escrowed(repo, reply["run_id"])
    return reply, script, token


def _hand_to_other_launcher(repo, run_id: str) -> None:
    path = run_token._record_path(repo, run_id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["launcher_pid"] = _other_live_pid()
    path.write_text(json.dumps(record), encoding="utf-8")


def test_a_second_launchers_carry_prior_mint_is_refused_and_the_holder_still_admits(tmp_path) -> None:
    (tmp_path / ".git").mkdir()
    holder = run_token.mint(tmp_path, RUN, SCRIPT, session_id="holder", launcher_pid=_other_live_pid())
    with pytest.raises(run_token.RunInFlight) as raised:
        run_token.mint(tmp_path, RUN, SCRIPT, session_id="second", carry_prior=True)
    assert raised.value.run_id == RUN and raised.value.holder_pid == _other_live_pid()
    assert run_token.admits(tmp_path, RUN, holder, SCRIPT)


def test_a_warm_served_mint_names_no_holder_so_a_later_launcher_is_not_refused(tmp_path) -> None:
    from coordinator_core.session import core

    (tmp_path / ".git").mkdir()
    with core.warm_served_request(True):
        run_token.mint(tmp_path, RUN, SCRIPT, session_id="warm")
    assert "launcher_pid" not in json.loads(run_token._record_path(tmp_path, RUN).read_text(encoding="utf-8"))
    run_token.mint(tmp_path, RUN, SCRIPT, session_id="second", carry_prior=True, launcher_pid=_other_live_pid())


def test_dispatch_emit_returns_run_token_in_flight_and_the_holders_token_stays_admitted(repo, composed) -> None:
    first, script, holder = _emit(repo)
    run_id = first["run_id"]
    _hand_to_other_launcher(repo, run_id)
    assert run_token.admits(repo, run_id, holder, script)
    with pytest.raises(resume_gate.ResumeRefused) as raised:
        _emit(repo)
    assert raised.value.reason == "run-token-in-flight" == resume_gate.REFUSE_RUN_TOKEN_IN_FLIGHT
    assert run_id in str(raised.value)
    assert run_token.admits(repo, run_id, holder, script)


def test_a_refire_after_the_reaper_halts_the_holder_mints_a_new_token_and_keeps_the_old_for_landing(tmp_path) -> None:
    (tmp_path / ".git").mkdir()
    old = run_token.mint(tmp_path, RUN, SCRIPT, launcher_pid=_other_live_pid())
    directory = record_dir(tmp_path, RUN)
    directory.mkdir(parents=True, exist_ok=True)
    halted_run.write_halt_marker(directory, halted="wall_timeout", sizing_rel=None, reason="wall")
    assert not run_token.admits(tmp_path, RUN, old, SCRIPT)
    fresh = run_token.mint(tmp_path, RUN, SCRIPT, carry_prior=True)
    halted_run.mark_resumed(directory)
    assert fresh != old
    assert run_token.admits(tmp_path, RUN, fresh, SCRIPT)
    assert run_token.admits(tmp_path, RUN, old, SCRIPT)
    newer = run_token.mint(tmp_path, RUN, SCRIPT)
    assert run_token.admits(tmp_path, RUN, newer, SCRIPT)
    assert not run_token.admits(tmp_path, RUN, old, SCRIPT)


@pytest.mark.parametrize("launcher_child", [False, True])
def test_the_holders_own_reemit_carries_its_token_without_run_in_flight(repo, composed, launcher_child) -> None:
    extra = {"launcher_child": True} if launcher_child else {}
    first, script, holder = _emit(repo, **extra)
    run_id = first["run_id"]
    again, _script, renewed = _emit(repo, **extra)
    assert again["run_id"] == run_id
    assert run_token.admits(repo, run_id, holder, script)
    assert run_token.admits(repo, run_id, renewed, script)
