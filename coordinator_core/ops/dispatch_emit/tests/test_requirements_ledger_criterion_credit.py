"""judge credits a met `criterion` verdict item to the register rows the plan maps, and only those."""

from __future__ import annotations

from datetime import datetime

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

pytestmark = pytest.mark.complete

PLAN = """---
title: "plan"
register_claims:
  sizing: "state/sizings/2026-11/x.yaml"
  rows: ["R1"]
---

# plan

## Tasks

```yaml plan-tasks
- id: C1
  title: the work
  register_rows: ["R2"]
  disposition: open
```
"""


def _ledger(*ids):
    return rl.Ledger(
        items=tuple(rl.Item(i, f"text {i}", "pm", "2026-11-16T00:00:00Z", anchor="pm_verbatims") for i in ids),
        all_of_pm_ask=False,
    )


def _ledger_no_time(rid):
    """A `pm_verbatims` row as the register holds it: no time of its own."""
    return rl.Ledger((rl.Item(rid, f"text {rid}", "pm_verbatims", "", anchor="pm_verbatims"),), all_of_pm_ask=True)


def _verdict(**criterion):
    return {"items": [{"id": "criterion", "status": "met", **criterion}]}


READ_AT = "2026-11-16T12:00:00Z"
BEFORE, AFTER = "2026-11-16T11:00:00Z", "2026-11-16T13:00:00Z"


def _digest(text):
    return rl._row_digest({rl.rr.ROW_TEXT: text})


def _basis(*ids):
    return (datetime.fromisoformat(READ_AT.replace("Z", "+00:00")), {i: _digest(f"text {i}") for i in ids})


def _credited(origin="pm_verbatims", at="", *, basis=None, arrivals=None) -> bool:
    """Does the met criterion verdict reach the plan-mapped row R2?"""
    item = rl.Item("R2", "text R2", origin, at, anchor=origin)
    ledger = rl.Ledger(items=(item,), all_of_pm_ask=True)
    out = rl.judge(
        ledger, _verdict(met_by=["x"]), plan_text=PLAN, verdict_basis=basis, arrivals=arrivals,
    )
    return out["pass"]


@pytest.mark.parametrize(
    "origin,at,arrivals,expected",
    [
        ("pm_verbatims", "", None, True),
        ("pm_verbatims", "", {"R2": BEFORE}, True),
        ("pm_verbatims", "", {"R2": READ_AT}, True),
        ("pm_verbatims", "", {"R2": AFTER}, False),
        ("revision", BEFORE, None, True),
        ("revision", READ_AT, None, True),
        ("revision", AFTER, None, False),
        ("revision", "garbled", None, True),
    ],
)
def test_with_a_basis_a_row_live_at_the_read_is_credited_unless_it_arrived_later(origin, at, arrivals, expected):
    assert _credited(origin, at, basis=_basis("R1", "R2"), arrivals=arrivals) is expected


@pytest.mark.parametrize("at", [BEFORE, READ_AT, AFTER])
def test_a_row_outside_the_basis_is_not_credited_whatever_its_time(at):
    assert _credited("revision", at, basis=_basis("R1")) is False
    assert _credited("pm_verbatims", basis=_basis("R1")) is False


@pytest.mark.parametrize(
    "origin,at,arrivals",
    [
        ("pm_verbatims", "", None),
        ("pm_verbatims", "", {"R1": AFTER}),
        ("pm_verbatims", "", {"R2": BEFORE}),
        ("revision", BEFORE, None),
        ("revision", "garbled", None),
    ],
)
def test_without_a_basis_no_row_is_credited(origin, at, arrivals):
    assert _credited(origin, at, arrivals=arrivals) is False


@pytest.mark.parametrize("closed", [None, "", READ_AT])
def test_without_a_basis_an_omitted_mapped_row_is_judgeable_whatever_the_reopen_stamp(closed):
    out = rl.judge(_ledger_no_time("R2"), _verdict(), plan_text=PLAN, reopen_closed_at=closed)
    assert out["failures"] == [{"id": "R2", "reason": rl.JUDGEABLE_REASON, "judgeable": True}]


def test_a_row_revised_in_after_the_read_is_refused_while_the_reopen_is_still_later():
    out = rl.judge(
        rl.Ledger(items=(rl.Item("R2", "t", "revision", AFTER, anchor=f"revision@{AFTER}"),), all_of_pm_ask=True),
        _verdict(), plan_text=PLAN, verdict_basis=_basis("R1"), reopen_closed_at="2026-11-16T14:00:00Z",
    )
    assert out["failures"] == [{"id": "R2", "reason": rl.JUDGEABLE_REASON, "judgeable": True}]


@pytest.mark.parametrize("arrived,reason", [(BEFORE, rl.JUDGEABLE_REASON), (AFTER, rl.UNJUDGED_REASON)])
def test_a_pm_rows_recorded_arrival_picks_the_refusal_reason_against_the_closed_reopen(arrived, reason):
    out = rl.judge(
        _ledger_no_time("R2"), _verdict(), plan_text=PLAN, verdict_basis=_basis("R1"),
        arrivals={"R2": arrived}, reopen_closed_at=READ_AT,
    )
    assert [f["reason"] for f in out["failures"]] == [reason]


def test_an_own_verdict_row_stands_for_a_later_row():
    verdict = {"items": [{"id": "criterion", "status": "met"}, {"id": "R2", "status": "met", "met_by": ["x"]}]}
    out = rl.judge(_ledger("R2"), verdict, plan_text=PLAN, verdict_basis=_basis("R1"))
    assert not [f for f in out["failures"] if f["reason"] in (rl.JUDGEABLE_REASON, rl.UNJUDGED_REASON)]


def test_a_reused_id_with_other_words_is_not_credited():
    item = rl.Item("R2", "other words", "pm_verbatims", "", anchor="pm_verbatims")
    out = rl.judge(rl.Ledger((item,), all_of_pm_ask=True), _verdict(), plan_text=PLAN, verdict_basis=_basis("R2"))
    assert [(f["id"], f["reason"]) for f in out["failures"]] == [("R2", rl.JUDGEABLE_REASON)]


def test_the_basis_is_read_only_from_its_json_shape(tmp_path):
    marker = tmp_path / rl.VERIFY_READ_MARKER
    assert rl.verdict_basis_of(tmp_path) is None
    for bad in ("1\n", "[]", '{"at": "2026-11-16T12:00:00Z"}', '{"at": "soon", "rows": {}}', '{"at": "2026-11-16T12:00:00Z", "rows": ["R1"]}', "{"):
        marker.write_text(bad, encoding="utf-8")
        assert rl.verdict_basis_of(tmp_path) is None, bad
    marker.write_text(f'{{"at": "{READ_AT}", "rows": {{"R1": "{_digest("text R1")}"}}}}\n', encoding="utf-8")
    assert rl.verdict_basis_of(tmp_path) == _basis("R1")


def test_the_last_arrival_line_for_an_id_wins_and_a_torn_line_is_skipped(tmp_path):
    assert rl.row_arrivals_of(tmp_path) == {}
    (tmp_path / rl.ROW_ARRIVALS_FILE).write_text(
        f'{{"id": "R2", "at": "{BEFORE}"}}\n{{"id": "R2", "at": "{AFTER}"}}\n{{"id": "R', encoding="utf-8",
    )
    assert rl.row_arrivals_of(tmp_path) == {"R2": AFTER}


def test_a_met_criterion_credits_the_rows_the_plan_maps():
    out = rl.judge(_ledger("R1", "R2"), _verdict(), plan_text=PLAN, verdict_basis=_basis("R1", "R2"))
    assert out["pass"] is True and out["failures"] == []


def test_an_unmapped_unjudged_row_still_fails():
    out = rl.judge(_ledger("R1", "R2", "R3"), _verdict(), plan_text=PLAN, verdict_basis=_basis("R1", "R2", "R3"))
    assert not out["pass"]
    assert [f["id"] for f in out["failures"]] == ["R3"]
    assert out["failures"][0]["reason"] == rl.JUDGEABLE_REASON


def test_a_criterion_that_is_not_met_credits_nothing():
    out = rl.judge(_ledger("R1"), {"items": [{"id": "criterion", "status": "not_met"}]}, plan_text=PLAN)
    assert [f["id"] for f in out["failures"]] == ["R1"]


def test_no_plan_text_credits_nothing():
    out = rl.judge(_ledger("R1"), _verdict())
    assert [f["id"] for f in out["failures"]] == ["R1"]


def test_the_credit_carries_the_criterion_hand_built_refusal():
    from coordinator_core.ops import requirement_register as rr

    verdict = _verdict(**{rr.JUDGE_EVIDENCE_ENTRY_POINT: rr.EVIDENCE_HAND_BUILT})
    out = rl.judge(_ledger("R1"), verdict, plan_text=PLAN, verdict_basis=_basis("R1"))
    assert not out["pass"]
    assert rl.HAND_BUILT_REASON in [f["reason"] for f in out["failures"] if f["id"] == "R1"]


def test_an_own_verdict_row_outranks_the_credit():
    verdict = {"items": [{"id": "criterion", "status": "met"}, {"id": "R1", "status": "drifted"}]}
    out = rl.judge(_ledger("R1"), verdict, plan_text=PLAN)
    assert [f["id"] for f in out["failures"]] == ["R1"]
    assert out["failures"][0]["reason"].startswith("drifted")
