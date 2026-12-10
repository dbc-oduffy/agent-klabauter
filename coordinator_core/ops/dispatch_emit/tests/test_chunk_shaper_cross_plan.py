"""The chunk shaper never merges rows of different source plans; a same-plan merge keeps its Spec: line first."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit.chunk_shaper import _candidate, _disjoint_candidate, shape_rows
from coordinator_core.ops.dispatch_emit.emit import _row_source_plan
from coordinator_core.ops.dispatch_emit.spine_read import EmitterRow
from coordinator_core.ops.dispatch_emit.wave_map import build_waves


def _row(rid: str, plan, writes: list, **kw) -> EmitterRow:
    spec = f"Spec: {plan} ({rid})\n" if plan else ""
    return EmitterRow(
        id=rid, title=rid, surface="x", writes=writes, reads=[], depends_on=kw.pop("depends_on", []),
        agent_model=None, agent_type=None, body=f"{spec}small body of {rid}", **kw,
    )


def _wave_of(rows: list) -> dict:
    return {r.id: n for n, w in enumerate(build_waves(rows)) for r in w}


def test_two_small_rows_from_two_plans_stay_separate_with_their_own_spec():
    a = _row("A1", "docs/plans/a.md", ["x/shared.py"])
    b = _row("B1", "docs/plans/b.md", ["x/shared.py"])
    assert not _candidate(a, b)
    out = shape_rows([a, b])
    assert out.merges == []
    assert [r.id for r in out.rows] == ["A1", "B1"]
    assert [_row_source_plan(r) for r in out.rows] == ["docs/plans/a.md", "docs/plans/b.md"]


def test_disjoint_same_wave_rows_from_two_plans_stay_separate():
    a = _row("A1", "docs/plans/a.md", ["x/a.py"])
    b = _row("B1", "docs/plans/b.md", ["x/b.py"])
    assert not _disjoint_candidate(a, b, _wave_of([a, b]))
    assert shape_rows([a, b]).merges == []


def test_ordered_rows_from_two_plans_stay_separate():
    a = _row("A1", "docs/plans/a.md", ["x/a.py"])
    b = _row("B1", "docs/plans/b.md", ["x/b.py"], depends_on=["A1"])
    assert shape_rows([a, b]).merges == []


def test_plan_row_and_planless_row_stay_separate():
    a = _row("A1", "docs/plans/a.md", ["x/shared.py"])
    b = _row("R1", None, ["x/shared.py"])
    assert shape_rows([a, b]).merges == []


def test_same_plan_rows_merge_and_keep_the_spec_line_first():
    a = _row("A1", "docs/plans/a.md", ["x/shared.py"])
    b = _row("A2", "docs/plans/a.md", ["x/shared.py"])
    out = shape_rows([a, b])
    assert out.merges == [("A1+A2", ("A1", "A2"))]
    (merged,) = out.rows
    assert _row_source_plan(merged) == "docs/plans/a.md"
    assert merged.body.count("Spec:") == 1
    assert merged.body.index("## A1: A1") < merged.body.index("## A2: A2")
    assert "small body of A1" in merged.body and "small body of A2" in merged.body


def test_planless_rows_still_merge():
    a = _row("R1", None, ["x/shared.py"])
    b = _row("R2", None, ["x/shared.py"])
    out = shape_rows([a, b])
    assert out.merges == [("R1+R2", ("R1", "R2"))]
    assert out.rows[0].body.startswith("## R1: R1\n")
