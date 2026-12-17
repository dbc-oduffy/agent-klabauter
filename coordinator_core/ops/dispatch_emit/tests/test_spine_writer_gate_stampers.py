"""The line-level stampers render scalars through spine_dump and refuse a stamped body that does not safe_load."""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.execute_plan_assemble import row_spans
from coordinator_core.frontmatter.body_blocks import locate_fenced_block
from coordinator_core.ops import spine_dump
from coordinator_core.ops.dispatch_emit.plan_row_coding import close_memo_rows_delivered, flip_rows_coded
from coordinator_core.ops.dispatch_emit.tests.test_plan_row_coding import _PLAN, _SHA
from coordinator_core.ops.spine_dump import SpineWriteRefused

DETAIL = "owed by this plan: the C6 memo #x"
MEMO_PLAN = _PLAN.replace("- id: C2\n", "- id: C2\n  kind: memo-send\n", 1)


def _rows(text: str) -> dict:
    return {r["id"]: r for r in yaml.safe_load(locate_fenced_block(text).body)}


def test_flip_with_colon_and_hash_detail_round_trips_and_leaves_other_lines_alone() -> None:
    text, flipped = flip_rows_coded(_PLAN, {"C1"}, _SHA, {"C1": DETAIL})

    assert flipped == ["C1"]
    rows = _rows(text)
    assert rows["C1"]["disposition_detail"] == DETAIL
    assert rows["C1"]["disposition_ref"] == _SHA
    assert rows["C2"] == _rows(_PLAN)["C2"]
    assert "- id: C2\n  title: tC2\n  change_kind: code-edit\n  surface: c2.py\n  disposition: open\n" in text


def test_flip_quotes_an_all_digit_sha_so_it_stays_a_string() -> None:
    text, _ = flip_rows_coded(_PLAN, {"C1"}, "1234567")
    assert _rows(text)["C1"]["disposition_ref"] == "1234567"


def test_flip_refuses_a_bad_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(body, updates, details=None):
        return body + "  disposition_detail: owed by this plan: the C6 memo\n", None

    monkeypatch.setattr(row_spans, "_stamp_rows_in_body", broken)

    with pytest.raises(SpineWriteRefused):
        flip_rows_coded(_PLAN, {"C1"}, _SHA)


def test_flip_still_flips_after_the_gate_for_a_crlf_plan() -> None:
    crlf = _PLAN.replace("\n", "\r\n")
    text, flipped = flip_rows_coded(crlf, {"C1"}, _SHA, {"C1": DETAIL})
    assert flipped == ["C1"]
    assert _rows(text.replace("\r\n", "\n"))["C1"]["disposition_detail"] == DETAIL


def test_close_memo_rows_with_colon_and_hash_receiver_round_trips() -> None:
    text, closed = close_memo_rows_delivered(MEMO_PLAN, {"C2": ("memo-#1: ref", "peer: x #y")})

    assert closed == ["C2"]
    row = _rows(text)["C2"]
    assert row["disposition_ref"] == "memo-#1: ref"
    assert row["disposition_detail"] == "memo sent to peer: x #y; receipt memo-#1: ref"
    assert row["delivered_via"] == "memo"


def test_close_memo_rows_refuses_a_bad_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spine_dump, "render_spine_scalar", lambda value: "a: b: c")

    with pytest.raises(SpineWriteRefused):
        close_memo_rows_delivered(MEMO_PLAN, {"C2": ("r1", "peer")})
