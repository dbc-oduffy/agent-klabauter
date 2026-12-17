"""Durable order_rows become declared edges: the built waves and the manifest `after` sets keep W2 before W1."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.spine_read import EmitterRow
from coordinator_core.ops.dispatch_emit.wave_map import WaveCycleError, build_waves, dag_from_waves

pytestmark = pytest.mark.complete


def _row(id_, writes, depends_on=None):
    return EmitterRow(
        id=id_, title=f"title-{id_}", surface="test", writes=writes, reads=[], depends_on=depends_on or [],
    )


def _rows():
    return [_row("C1", ["c1.py"]), _row("W1", ["w1.py"], [{"chunk": "C1"}]), _row("W2", ["w2.py"])]


def _wave_of(waves):
    return {row.id: i for i, wave in enumerate(waves) for row in wave}


def _after(waves, order):
    return {node.row.id: set(node.after) for node in dag_from_waves(waves, order=order).nodes}


def test_order_rows_place_w2_in_an_earlier_wave_than_w1() -> None:
    waves = build_waves(_rows(), priority=["W2", "W1"])
    wave_of = _wave_of(waves)
    assert wave_of["W2"] < wave_of["W1"]
    assert wave_of["C1"] < wave_of["W1"]


def test_without_order_rows_w1_does_not_wait_on_w2() -> None:
    waves = build_waves(_rows())
    assert _wave_of(waves)["W2"] == _wave_of(waves)["C1"]
    assert "W2" not in _after(waves, ())["W1"]


def test_manifest_after_set_of_w1_carries_w2_and_c1() -> None:
    order = ["W2", "W1"]
    after = _after(build_waves(_rows(), priority=order), order)
    assert after["W1"] == {"C1", "W2"}


def test_a_held_or_absent_id_does_not_break_the_chain() -> None:
    order = ["W2", "GONE", "W1"]
    after = _after(build_waves(_rows(), priority=order), order)
    assert "W2" in after["W1"]


def test_order_against_an_authored_depends_on_reports_the_order_rows_leg() -> None:
    rows = [_row("A", ["a.py"], [{"chunk": "B"}]), _row("B", ["b.py"])]
    with pytest.raises(WaveCycleError) as raised:
        build_waves(rows, priority=["A", "B"])
    assert "declared: order_rows" in str(raised.value)
    assert "declared: depends_on" in str(raised.value)


def test_order_agreeing_with_depends_on_is_not_a_cycle() -> None:
    rows = [_row("A", ["a.py"], [{"chunk": "B"}]), _row("B", ["b.py"])]
    waves = build_waves(rows, priority=["B", "A"])
    assert _wave_of(waves)["B"] < _wave_of(waves)["A"]
