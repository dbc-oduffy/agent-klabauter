"""An order_rows or accept_partial ruling made after a dependents_unstarted halt releases its unchanged-holder refusal for the refire.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_revise_order_rows_carry_refired_successor.py -q
"""

from __future__ import annotations

import json
import time

from coordinator_core.ops.dispatch_emit import refire_noop, run_order
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_dependents_unstarted_refire_unchanged_holder import _halt, _run_id


def _successor(repo, halted_id: str, accept: bool = False, order_at: str | None = None) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() + 60))
    name = f"ask-{stamp}-def456"
    record = repo / RECORD_DIR_ROOT / name
    record.mkdir(parents=True)
    (record / "run.json").write_text(json.dumps({"sizing_rel": REL, "resumed_from": halted_id}), encoding="utf-8")
    if accept:
        (record / "accept_partial.jsonl").write_text(
            json.dumps({"chunk": "C4", "reason": "delivered", "at": "2026-12-10T00:00:00Z"}) + "\n", encoding="utf-8")
    if order_at is not None:
        run_order.record(record, ["C3"], order_at)
    return name


def test_a_halt_with_no_later_ruling_is_still_refused(repo):  # noqa: F811
    run_id = _run_id()
    _halt(repo, run_id)
    _successor(repo, run_id)

    assert refire_noop.unchanged_holder_reason(repo, run_id) is not None


def test_a_successor_that_accepted_the_holder_partial_releases_the_refusal(repo):  # noqa: F811
    run_id = _run_id()
    _halt(repo, run_id)
    _successor(repo, run_id, accept=True)

    assert refire_noop.unchanged_holder_reason(repo, run_id) is None


def test_order_rows_recorded_on_the_successor_after_the_halt_release_the_refusal(repo):  # noqa: F811
    run_id = _run_id()
    _halt(repo, run_id)
    _successor(repo, run_id, order_at="2099-01-01T00:00:00Z")

    assert refire_noop.unchanged_holder_reason(repo, run_id) is None


def test_order_rows_recorded_before_the_halt_do_not_release_it(repo):  # noqa: F811
    run_id = _run_id()
    _halt(repo, run_id)
    _successor(repo, run_id, order_at="2000-01-01T00:00:00Z")

    assert refire_noop.unchanged_holder_reason(repo, run_id) is not None
