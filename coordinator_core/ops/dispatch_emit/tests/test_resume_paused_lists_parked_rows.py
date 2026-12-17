"""dispatch.resume_paused names the rows `workflow.revise park_rows` holds out of the resumed run."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import halt_pauses, run_park_rows
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_resume_paused_commit_token import (  # noqa: F401
    RUN, _halt, repo,
)


def test_the_reply_lists_each_parked_row_with_its_reason(repo):
    _halt(repo)
    run_park_rows.record(
        record_dir(repo, RUN),
        [{"row": "C2", "reason": "plugin build"}, {"row": "C10", "reason": "L02"}],
        "2026-12-17T10:00:00Z",
    )
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    assert reply["parked_rows"] == [{"row": "C10", "reason": "L02"}, {"row": "C2", "reason": "plugin build"}]


def test_the_reply_has_no_parked_rows_key_when_none_is_parked(repo):
    _halt(repo)
    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert reply["exit_code"] == 0, reply
    assert "parked_rows" not in reply
