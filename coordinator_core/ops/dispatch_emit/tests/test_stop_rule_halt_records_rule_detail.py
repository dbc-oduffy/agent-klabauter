"""A stop_rule halt records rule_id, threshold and observed, and names them in its reason."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.tests.test_stop_rule_halt_records_row_return import (
    _run_wrap,
    _script,
    _wrap,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

LINE = "STOP-RULE-FIRED: rule_id=R7-no-regress | threshold=failures <= 2 | observed=5 failures in 40 runs"


def test_halt_record_and_reason_carry_the_three_values(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_wrap(_wrap(_script(monkeypatch)), ["C1"], "C1", {"C1": "DONE: x\n" + LINE})
    h = out["halted"]
    assert h["halted"] == "stop_rule" and h["stopped_rows"] == ["C1"]
    assert h["rule_id"] == "R7-no-regress"
    assert h["threshold"] == "failures <= 2"
    assert h["observed"] == "5 failures in 40 runs"
    assert h["stop_rule_line"] == LINE
    for v in ("R7-no-regress", "failures <= 2", "5 failures in 40 runs"):
        assert v in h["reason"]


def test_an_unparseable_line_halts_and_records_the_raw_line_with_unknowns(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = 'STOP-RULE-FIRED: "if X, stop". X held.'
    out = _run_wrap(_wrap(_script(monkeypatch)), ["C1"], "C1", {"C1": "DONE: x\n" + raw})
    h = out["halted"]
    assert h["halted"] == "stop_rule"
    assert (h["rule_id"], h["threshold"], h["observed"]) == ("unknown", "unknown", "unknown")
    assert h["stop_rule_line"] == raw
    assert "[rule_id=unknown; threshold=unknown; observed=unknown]" in h["reason"]


def test_a_partly_stated_line_marks_only_the_missing_fields_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_wrap(
        _wrap(_script(monkeypatch)), ["C1"], "C1", {"C1": "DONE\nSTOP-RULE-FIRED: rule_id=A | observed=9"}
    )
    h = out["halted"]
    assert (h["rule_id"], h["threshold"], h["observed"]) == ("A", "unknown", "9")


def test_the_worker_clause_asks_for_all_three() -> None:
    clause = emit._stop_rule_clause()
    for k in ("rule_id=", "threshold=", "observed="):
        assert k in clause
