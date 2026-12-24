"""A revise row added pre-verify, after execute needing code, or after verify is judged in the same run.

Each test drives the composed engine-ask script's late/follow-up/reopen legs under node and the op-level
`workflow.revise` / `workflow.late_rows` replies, and ends on a judged-met verdict with no halt, no refire and no
UNJUDGED_REASON."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as tcl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import repo as _bare_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_late_revise_row_judged_e2e import (  # noqa: F401
    RUN,
    _ledger_ids,
    _no_runner_byte_cap,
    _revise,
    _run_composed_late_legs,
    _run_reopen,
    _stage,
    _verdict,
    repo,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process, pytest.mark.usefixtures("readable_compose")]


@pytest.fixture(autouse=True)
def _literal_script(monkeypatch):
    """These tests cut named pieces out of the composed text, so it is composed unminified."""
    from coordinator_core.ops.dispatch_emit.tests._node_support import literal_script_text

    literal_script_text(monkeypatch)


def _assert_judged_clean(ledger, ids) -> None:
    judged = rl.judge(ledger, _verdict(ids))
    assert judged["failures"] == [], judged
    assert rl.UNJUDGED_REASON not in json.dumps(judged)


def test_a_row_revised_before_verify_is_judged_in_the_same_pass(repo, tmp_path) -> None:
    staged = list(_stage(repo)["ledger_item_ids"])
    out = _revise(repo, "also cover Windows")
    added = out["item"]
    assert "lands_on_refire" not in out and "judged_in_run" not in out
    assert rl.late_rows(repo, RUN) == [added]

    run = _run_composed_late_legs([[], [added]], tmp_path)
    assert run["halted"] is None and run["verifyIds"] == [added]
    assert run["order"][-1] == "verify"

    ledger = rl.read_ledger(repo, record_dir(repo, RUN))
    _assert_judged_clean(ledger, [*staged, added])
    assert sorted([*staged, added]) == sorted(_ledger_ids(repo))


def test_a_row_served_by_a_no_change_row_after_execute_runs_one_follow_up_wave_then_is_judged(repo, tmp_path) -> None:
    staged = list(_stage(repo)["ledger_item_ids"])
    r2 = _revise(repo, "also cover Windows")["item"]
    r3 = _revise(repo, "and cover macOS")["item"]
    served = [*staged, r2, r3]
    assert rl.late_rows(repo, RUN, served=served) == []
    assert rl.late_rows(repo, RUN, served=served, rework=[r2, r3]) == [r2, r3]

    first = {"late_rows": [r2]}
    run = _run_composed_late_legs([first, {"late_rows": [r2], "rework_rows": [r2]}], tmp_path, host_reads=True)
    labels = [e for e in run["order"] if isinstance(e, str)]
    assert labels.count("ledger-late") == 2 and len([x for x in labels if x.endswith("C2")]) == 2, labels
    assert run["halted"] is None and run["verifyIds"] == [r2] and run["order"][-1] == "verify"
    again = _run_composed_late_legs([first, {"late_rows": [r2], "rework_rows": [r2]}], tmp_path, host_reads=True)
    assert [e for e in again["order"] if isinstance(e, str)].count("ledger-late") == 2

    ledger = rl.read_ledger(repo, record_dir(repo, RUN))
    _assert_judged_clean(ledger, [*staged, r2, r3])


def test_a_row_revised_after_verify_reopens_verify_for_that_row_only(repo, tmp_path) -> None:
    staged = list(_stage(repo)["ledger_item_ids"])
    rl.write_late_leg_witness(record_dir(repo, RUN), True)
    r2 = _revise(repo, "also cover Windows")["item"]
    assert rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=repo)["late_rows"] == [r2]

    reply = _revise(repo, "and cover macOS")
    r3 = reply["item"]
    assert reply["judged_in_run"] is True and "lands_on_refire" not in reply, reply
    assert "next" not in reply or reply["next"].get("kind") != "refire"

    held = [*staged, r2]
    after = rl._late_rows_handler({"run_id": RUN, "after_verify": True, "judged": held}, repo_root=repo)
    assert after["late_rows"] == [r3]

    ledger = rl.read_ledger(repo, record_dir(repo, RUN))
    omitted = rl.judge(ledger, _verdict(held))
    assert [f["id"] for f in omitted["failures"] if f.get("judgeable")] == [r3]
    assert rl.UNJUDGED_REASON not in json.dumps(omitted)
    refusal = tcl._judgeable_refusal(omitted["failures"])
    assert refusal["refused"] == "ledger-row-judgeable" and refusal["judgeable_ids"] == [r3]
    assert rl.UNJUDGED_REASON not in refusal["error"]

    reopened = _run_reopen(tmp_path, [r3])
    assert reopened["asked"] == [[r3]] and reopened["verifyIds"] == [r3]
    by_id = {i["id"]: i for i in reopened["ledger"]["items"]}
    assert by_id[r3].get("reopened") is True
    assert not any(i.get("reopened") for k, i in by_id.items() if k != r3)

    _assert_judged_clean(ledger, [*held, r3])
