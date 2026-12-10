"""A refire stages without a row whose worker replied DONE (this run or a kept predecessor); a row with no DONE reply still refuses."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import resume_snapshot, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_resume_added_rows import (
    PLAN_REL,
    RUN,
    _plan,
    _row,
    _stage,
)

PRIOR = "r0"


def _snapshot(tmp_path: Path) -> None:
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["FA"], ["F3"], kept_run=PRIOR)


def test_a_row_that_replied_done_in_the_kept_predecessor_stages_without_refusal(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3"))
    row_returns.write(record_dir(tmp_path, PRIOR), {"FA": "DONE: FA wrote its file"})
    _snapshot(tmp_path)
    reply = _stage(tmp_path, ["F3"])
    assert "error" not in reply, reply
    [drop] = reply["dropped_rows"]
    assert drop["id"] == "FA" and PRIOR in drop["reason"] and "DONE" in drop["reason"]


def test_a_row_that_replied_done_in_this_run_stages_without_refusal(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3"))
    row_returns.write(record_dir(tmp_path, RUN), {"FA": "DONE: FA wrote its file"})
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["FA"], ["F3"])
    reply = _stage(tmp_path, ["F3"])
    assert "error" not in reply, reply
    [drop] = reply["dropped_rows"]
    assert drop["id"] == "FA" and RUN in drop["reason"]


def test_a_row_with_no_reply_still_refuses(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3"))
    _snapshot(tmp_path)
    assert _stage(tmp_path, ["F3"])["error"].startswith("ROWS-DROPPED-WITHOUT-REASON")


def test_a_non_done_reply_still_refuses(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3"))
    row_returns.write(record_dir(tmp_path, PRIOR), {"FA": "BLOCKED: FA could not start"})
    _snapshot(tmp_path)
    assert _stage(tmp_path, ["F3"])["error"].startswith("ROWS-DROPPED-WITHOUT-REASON")
