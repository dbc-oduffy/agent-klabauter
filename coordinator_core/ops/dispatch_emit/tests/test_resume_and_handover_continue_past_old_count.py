"""The headroom resplit and the reverify admit gate continue past their old counts."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import op, reverify_delivery








def test_the_headroom_resplit_continues_past_the_old_three_tries() -> None:
    seen: list = []

    def resplit(tightened: float):
        seen.append(tightened)
        return "p2" if len(seen) == 7 else None

    first_new, tried = op._resplit_tightening(0.9, resplit)
    assert first_new == "p2" and tried == 7 and len(seen) == 7
    assert seen == sorted(seen, reverse=True)


def test_the_headroom_resplit_ends_at_the_floor_not_at_a_count() -> None:
    seen: list = []
    first_new, tried = op._resplit_tightening(0.9, lambda t: seen.append(t))
    assert first_new is None and tried == len(seen) > 3
    assert min(seen) >= op._HEADROOM_FLOOR


def test_the_reverify_admit_gate_waits_until_admitted_with_no_retry_count() -> None:
    gate = reverify_delivery._ADMIT_GATE
    assert not hasattr(reverify_delivery, "_ADMIT_RETRIES")
    assert "until it admits" in gate and "up to" not in gate
    assert "leave the batch unrun and return status `error` naming the HOLD" not in gate
