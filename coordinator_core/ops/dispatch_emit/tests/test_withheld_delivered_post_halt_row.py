"""`resumable_plan` credits a row as delivered in the halted run's withheld own delta only when the halted run
carried that row: a row added to the plan after the halt, whose writes the withheld delta holds, stays open;
a row the run carried keeps its credit; a halted run with no manifest credits nothing."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.sizing_fire import halted_run_row_ids, resumable_plan, withheld_delivered_rows
from coordinator_core.ops.dispatch_emit.tests.test_all_done_m_plus_refire_reaches_commit import (  # noqa: F401
    _HALTED_RUN,
    _incident_shape,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL

pytestmark = pytest.mark.spawns_process

_POST_HALT_ROW = "C6"
_HELD_WRITE = "pkg/c2.py"
_DELIVERY_REASON = "delivered in the halted run's withheld own delta"


def _add_post_halt_row(root):
    plan = root / PLAN_REL
    text = plan.read_text(encoding="utf-8").rstrip("\n").removesuffix("```")
    row = f"- id: {_POST_HALT_ROW}\n  title: Late\n  disposition: open\n  writes:\n    - {_HELD_WRITE}\n"
    plan.write_text(text + row + "```\n", encoding="utf-8", newline="\n")


def _resume(root):
    return resumable_plan({"plan": PLAN_REL}, REL, root, "m_plus", eviction_run_id=_HALTED_RUN)


def test_a_row_added_after_the_halt_on_withheld_held_paths_stays_open(repo):  # noqa: F811
    _incident_shape(repo)
    _add_post_halt_row(repo)
    resume = _resume(repo)
    reasons = dict(resume.not_run_reasons)
    assert _POST_HALT_ROW in (resume.ledger.unlanded if resume.ledger else resume.incomplete)
    assert _POST_HALT_ROW not in reasons or reasons[_POST_HALT_ROW] != _DELIVERY_REASON, reasons
    assert reasons.get("C2") == _DELIVERY_REASON, reasons


def test_a_row_the_halted_run_carried_keeps_its_credit(repo):  # noqa: F811
    _incident_shape(repo)
    rows = [{"id": "C2", "disposition": "open", "writes": [_HELD_WRITE]}]
    assert withheld_delivered_rows(repo, rows, _HALTED_RUN) == frozenset({"C2"})
    reasons = dict(_resume(repo).not_run_reasons)
    assert reasons.get("C2") == _DELIVERY_REASON and reasons.get("C3") == _DELIVERY_REASON, reasons


def test_a_row_with_the_same_held_writes_but_an_uncarried_id_is_not_credited(repo):  # noqa: F811
    _incident_shape(repo)
    rows = [
        {"id": "C2", "disposition": "open", "writes": [_HELD_WRITE]},
        {"id": _POST_HALT_ROW, "disposition": "open", "writes": [_HELD_WRITE]},
    ]
    assert withheld_delivered_rows(repo, rows, _HALTED_RUN) == frozenset({"C2"})


def test_an_absent_manifest_credits_nothing(repo):  # noqa: F811
    _incident_shape(repo)
    (repo / RECORD_DIR_ROOT / _HALTED_RUN / "manifest.json").unlink()
    assert halted_run_row_ids(repo / RECORD_DIR_ROOT / _HALTED_RUN) == frozenset()
    rows = [{"id": "C2", "disposition": "open", "writes": [_HELD_WRITE]}]
    assert withheld_delivered_rows(repo, rows, _HALTED_RUN) == frozenset()


def test_a_carried_row_that_never_returned_is_not_credited_by_a_sibling_s_held_write(repo):  # noqa: F811
    _incident_shape(repo, unreturned_row="C3")
    rows = [
        {"id": "C2", "disposition": "open", "writes": [_HELD_WRITE]},
        {"id": "C3", "disposition": "open", "writes": [_HELD_WRITE]},
    ]
    assert withheld_delivered_rows(repo, rows, _HALTED_RUN) == frozenset({"C2"})
