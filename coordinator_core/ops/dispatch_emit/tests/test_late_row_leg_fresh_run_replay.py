"""A fresh run (no resume script) that briefed its rows keeps the late-row leg's promise through verify.

Replay of the accb77 halt: the run's rows are briefed, a mid-run `workflow.revise` mints a row, and the pre-verify
`workflow.late_rows {verify_read: true}` must return that row instead of halting `ledger_rows_unstarted`. The script
is composed by `ask_compose` at default arguments (no `stop_after`), so it is minified and the literal late-leg
marker is absent from it."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_compose import script_carries_late_leg
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_resume_build import COMPOSED_SCRIPT_FILE
from coordinator_core.ops.dispatch_emit.tests.test_late_revise_row_judged_e2e import _compose
from coordinator_core.ops.dispatch_emit.tests.test_revise_live_briefed_late_row_lands import (
    NOTE,
    RUN,
    _plan,
    _stage,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import repo as _bare_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_revise_live_briefed_late_row_lands import repo  # noqa: F401

HALTED = "halted.json"


def _briefed_and_revised(repo):
    _plan(repo)
    staged = _stage(repo)
    assert staged["rows"] and all(r.get("brief_path") for r in staged["rows"])
    # Emission records whether its script carries the late leg; the minified text cannot say.
    rl.write_late_leg_witness(record_dir(repo, RUN), script_carries_late_leg(None))
    out = rl._handler({"run_id": RUN, "verbatim": NOTE}, repo_root=repo)
    return out


def test_the_composed_script_is_minified_so_the_literal_marker_is_absent():
    assert rl._LATE_LEG_MARKER not in _compose()


def test_fresh_run_revise_promises_the_late_leg_and_verify_read_returns_the_row_without_halting(repo):
    dir_ = record_dir(repo, RUN)
    assert not (dir_ / COMPOSED_SCRIPT_FILE).exists()
    out = _briefed_and_revised(repo)
    assert out["ok"] is True and out["run_live"] is True and out["refused"] == [], out
    assert out["briefed"] is True and "will_not_read" not in out, out
    assert "late-row leg" in out["note"], out
    item = out["item"]

    reply = rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=repo)
    assert reply.get(rl.LATE_ROWS_FIELD) == [item], reply
    assert not (dir_ / HALTED).exists()


def test_fresh_run_with_the_composed_minified_script_written_does_not_halt(repo):
    dir_ = record_dir(repo, RUN)
    out = _briefed_and_revised(repo)
    item = out["item"]
    (dir_ / COMPOSED_SCRIPT_FILE).write_text(_compose(), encoding="utf-8")
    reply = rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=repo)
    assert reply.get(rl.LATE_ROWS_FIELD) == [item], reply
    assert not (dir_ / HALTED).exists()
