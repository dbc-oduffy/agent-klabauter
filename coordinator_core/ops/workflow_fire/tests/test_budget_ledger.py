"""BudgetLedger states a spend only when every process reported one."""
from __future__ import annotations

import pytest

from coordinator_core.ops.workflow_fire.budget_ledger import BudgetLedger, output_tokens


def _events(*counts, **extra):
    return {"backend": "claude", "usage_events": [{"output_tokens": c} for c in counts], **extra}


def test_output_tokens_sums_events_and_takes_the_last_for_codex() -> None:
    assert output_tokens(_events(3, 4)) == 7
    assert output_tokens(_events(3, 4, backend="codex")) == 4
    assert output_tokens(_events(0)) == 0


@pytest.mark.parametrize("receipt", [
    {}, {"usage_events": []}, _events(1, None), _events(True), _events(-1), _events(1.5),
    _events(5, usage_incomplete=True), {"envelope_output_tokens": True},
    {"envelope_output_tokens": 9, "usage_incomplete": True},
])
def test_output_tokens_is_unknown(receipt) -> None:
    assert output_tokens(receipt) is None


def test_mistral_zero_count_is_unknown() -> None:
    assert output_tokens(_events(0, backend="mistral")) is None
    assert output_tokens(_events(5, backend="mistral")) == 5


def test_envelope_count_is_used_only_without_events() -> None:
    assert output_tokens({"envelope_output_tokens": 11}) == 11
    assert output_tokens(_events(2, envelope_output_tokens=11)) == 2


def test_in_flight_entries_keep_the_snapshot_known_until_close() -> None:
    ledger = BudgetLedger()
    ledger.spawned("a")
    ledger.spawned("b")
    ledger.settled("a", 5)
    assert ledger.snapshot() == {"spent": 5, "known_output_tokens": 5, "unknown": []}
    ledger.close()
    assert ledger.snapshot()["spent"] is None
    assert [u["key"] for u in ledger.snapshot()["unknown"]] == ["b"]


def test_unknown_entry_nulls_spent_and_is_named() -> None:
    ledger = BudgetLedger()
    ledger.spawned("a")
    ledger.settled("a", 5)
    ledger.spawned("b")
    ledger.settled("b", None, "no receipt")
    assert ledger.snapshot() == {"spent": None, "known_output_tokens": 5,
                                 "unknown": [{"key": "b", "reason": "no receipt"}]}


def test_new_ledger_has_spent_zero() -> None:
    assert BudgetLedger().snapshot() == {"spent": 0, "known_output_tokens": 0, "unknown": []}
