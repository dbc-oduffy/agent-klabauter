"""A refused dispatch.terminal_commit still lands the run's record-only commit and never a product path."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_run_dir_committed_at_terminal import (  # noqa: F401
    NEW_RECORD,
    RUN_DIR,
    TRACKED_RECORD,
    UNLANDED_BY_RUN,
    _git,
    _halt,
    _left_over,
    _refuse,
    _the_run_writes,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_a_refusal_stays_refused_and_lands_the_record_without_product(repo) -> None:
    owned = _the_run_writes(repo)
    head = _git(repo, "rev-parse", "HEAD").strip()

    out = _refuse(repo)

    assert out.get("refused") == "ledger-unmet" and out.get("committed") is False, out
    record = out["record_commit"]
    assert record.get("sha"), record
    assert {NEW_RECORD, TRACKED_RECORD, "docs/wiki/note.md"} <= set(record["paths"]), record
    assert not [p for p in record["paths"] if p.startswith(f"{RUN_DIR}/prompts/")], record  # prompts are local
    assert UNLANDED_BY_RUN not in record["paths"]
    assert _git(repo, "rev-parse", "HEAD").strip() == record["sha"] != head
    assert UNLANDED_BY_RUN in _git(repo, "ls-files", "--others", "--exclude-standard").split()
    assert _left_over(repo, owned) == {"untracked": [], "dirty": []}


def test_a_wrong_token_refusal_commits_nothing(repo) -> None:
    from coordinator_core.ops.dispatch_emit import run_token, terminal_commit
    from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
    from coordinator_core.ops.dispatch_emit.tests.test_run_dir_committed_at_terminal import RUN, SID, _verdict

    owned = _the_run_writes(repo)
    head = _git(repo, "rev-parse", "HEAD").strip()
    run_token.mint(repo, RUN, "run.mjs", session_id=SID)

    out = terminal_commit._handler(
        {
            "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(), "session_id": SID,
            "run_id": RUN, "run_token": "not-the-token", "ledger_verdict": _verdict("not_met"),
        },
        repo_root=repo / ".git",
    )

    assert out.get("refused") and not out.get("committed"), out
    assert "record_commit" not in out, out
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert _left_over(repo, owned)["untracked"]


def test_a_halted_call_gets_no_second_record_commit(repo) -> None:
    _the_run_writes(repo)

    out = _halt(repo)

    assert "record_commit" not in out, out
