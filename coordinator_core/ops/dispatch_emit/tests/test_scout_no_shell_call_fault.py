"""A scout that returns not_run with no shell call is re-asked once, then halts scout_no_shell_call; a refused exec still halts exec_refused."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import HALT_EXEC_REFUSED, HALT_SCOUT_NO_SHELL_CALL
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_engine_assemble import _DENY, _FULL, _drive

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.usefixtures("readable_compose")]

_NO_SHELL_CALL = {**_FULL, "exec_status": "not_run"}


def test_the_halt_kind_constant_names_the_fault() -> None:
    assert HALT_SCOUT_NO_SHELL_CALL == "scout_no_shell_call"
    assert HALT_SCOUT_NO_SHELL_CALL != HALT_EXEC_REFUSED


def test_two_not_run_returns_with_no_shell_call_halt_scout_no_shell_call_after_one_fresh_ask(tmp_path: Path) -> None:
    out = _drive(_NO_SHELL_CALL, None, [_NO_SHELL_CALL], tmp_path)
    assert len(out["calls"]) == 2
    assert out["halted"]["halted"] == HALT_SCOUT_NO_SHELL_CALL
    assert out["halted"]["halted"] != HALT_EXEC_REFUSED


def test_a_not_run_scout_gives_way_to_a_re_ask_that_runs(tmp_path: Path) -> None:
    ran = {**_FULL, "exec_status": "ran", "exit_code": 0, "stdout": '{"route": "plan"}', "stderr": "", "sizing_present": True}
    out = _drive(_NO_SHELL_CALL, None, [ran], tmp_path)
    assert len(out["calls"]) == 2
    assert out["halted"] is None


def test_a_refused_exec_still_halts_exec_refused_with_no_re_ask(tmp_path: Path) -> None:
    refused = {**_FULL, "exec_status": "refused", "exec_refusal": _DENY, "exit_code": 126}
    out = _drive(refused, None, [], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size"]
    assert out["halted"]["halted"] == HALT_EXEC_REFUSED
