"""Tests for bug_blitz.continuation: which rows the next run owes, and the record that names them."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.bug_blitz import continuation
from coordinator_core.ops.dispatch_emit.grind_admission import ROW_TOTAL_TOKENS, admit

_KW = dict(parent_stamp="20261129T172100Z", run_tag="bug-blitz-x", depth=0, appetite="sweep",
           target_ref="HEAD", session_id="sess")


def _rows(n: int = 210) -> list[str]:
    return [f"r{i}" for i in range(n)]


def test_210_rows_under_cap_200_carry_the_other_138_in_run_order() -> None:
    rows = _rows()
    adm = admit(rows, max_agent_calls=200, budget_tokens=210 * ROW_TOTAL_TOKENS)
    assert len(adm.admitted) == 72
    record = continuation.carry(
        adm.not_admitted, budget_tokens=210 * ROW_TOTAL_TOKENS,
        admitted_count=len(adm.admitted), **_KW,
    )
    assert record is not None
    assert record["carried_row_ids"] == rows[72:]
    assert len(record["carried_row_ids"]) == 138
    assert len(adm.admitted) + len(record["carried_row_ids"]) == 210


def test_empty_carry_is_none() -> None:
    assert continuation.carry((), budget_tokens=None, admitted_count=5, **_KW) is None


def test_nothing_admitted_is_none() -> None:
    assert continuation.carry(["r1"], budget_tokens=None, admitted_count=0, **_KW) is None


def test_explicit_budget_is_spent_down_across_the_chain() -> None:
    record = continuation.carry(
        ["r3", "r4"], budget_tokens=5 * ROW_TOTAL_TOKENS + 7, admitted_count=3, **_KW
    )
    assert record is not None
    assert record["budget_tokens"] == 2 * ROW_TOTAL_TOKENS + 7


def test_budget_remainder_below_one_row_is_none() -> None:
    assert continuation.carry(
        ["r3"], budget_tokens=4 * ROW_TOTAL_TOKENS - 1, admitted_count=3, **_KW
    ) is None
    assert continuation.carry(
        ["r3"], budget_tokens=4 * ROW_TOTAL_TOKENS, admitted_count=3, **_KW
    ) is not None


def test_none_budget_stays_none() -> None:
    record = continuation.carry(["r3"], budget_tokens=None, admitted_count=3, **_KW)
    assert record is not None and record["budget_tokens"] is None


def test_record_keys_targets_filtered_and_parent_token(tmp_path: Path) -> None:
    targets = [
        {"nodeid": "a::t1", "test_file": "a", "row_id": "r1"},
        {"nodeid": "a::t2", "test_file": "a", "row_id": "r2"},
    ]
    record = continuation.carry(
        ["r2"], budget_tokens=None, admitted_count=1, targets=targets, parent_token=True, **_KW
    )
    assert record is not None
    assert set(record) == {
        "parent_stamp", "run_tag", "carried_row_ids", "depth", "appetite", "budget_tokens",
        "target_ref", "session_id", "targets", "parent_token",
    }
    assert record["targets"] == [{"nodeid": "a::t2", "test_file": "a", "row_id": "r2"}]
    assert record["parent_token"] is True


def test_write_then_read_round_trips_with_lf_newlines(tmp_path: Path) -> None:
    record = continuation.carry(["r3"], budget_tokens=None, admitted_count=3, **_KW)
    assert record is not None
    continuation.write_record(tmp_path, record)
    raw = (tmp_path / continuation.CONTINUATION_FILE).read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n")
    assert continuation.read_record(tmp_path) == record


def test_read_record_absent_or_malformed_is_none(tmp_path: Path) -> None:
    assert continuation.read_record(tmp_path) is None
    (tmp_path / continuation.CONTINUATION_FILE).write_text("[1]", encoding="utf-8")
    assert continuation.read_record(tmp_path) is None
    (tmp_path / continuation.CONTINUATION_FILE).write_text("{", encoding="utf-8")
    assert continuation.read_record(tmp_path) is None
