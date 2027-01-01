"""ask_stage groups small same-wave rows into shared-agent groups and reports the manifest fanout."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import sibling_split
from coordinator_core.ops.dispatch_emit.ask_stage import stage

PLAN_REL = "docs/plans/2026-10-01-fanout.md"


@pytest.fixture(autouse=True)
def _sixteen_wide_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ask_stage` cuts a wave to the box's `runtime_cap` (2 on four cores), so the box is pinned."""
    monkeypatch.setattr(sibling_split, "runtime_cap", lambda cpus=None: 16)


def _plan(rows: list[str]) -> str:
    return "---\ndeliverable_id: dlv-fan-abc123\n---\n# Fan plan\n\n## Tasks\n\n```yaml plan-tasks\n" + "".join(rows) + "```\n"


def _row(rid: str, extra: str = "", body: str = "") -> str:
    text = (
        f"- id: {rid}\n  title: row {rid}\n  change_kind: code-edit\n  surface: pkg/{rid}.py\n"
        f"  writes:\n    - pkg/{rid}.py\n{extra}"
    )
    if body:
        text += "  body: |\n" + "".join(f"    {ln}\n" for ln in body.splitlines())
    return text


def _stage(tmp_path, rows):
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / PLAN_REL).write_text(_plan(rows), encoding="utf-8", newline="\n")
    return stage(tmp_path, run_id="r1", plan_rel=PLAN_REL)


def test_six_small_same_wave_rows_fall_into_two_groups(tmp_path: Path) -> None:
    m = _stage(tmp_path, [_row(f"C{i}") for i in range(1, 7)])
    groups = {r.group for r in m.rows}
    assert len(groups) == 2 and "" not in groups
    assert sorted(sum(1 for r in m.rows if r.group == g) for g in groups) == [2, 4]
    assert m.fanout["expectedAgents"] == 2
    assert m.fanout["units"] == 6
    assert m.fanout["basis"] == "exact"
    assert sorted(len(g) for g in m.fanout["groups"]) == [2, 4]


def test_group_id_is_wave_and_first_member(tmp_path: Path) -> None:
    m = _stage(tmp_path, [_row(f"C{i}") for i in range(1, 7)])
    by_id = {r.id: r for r in m.rows}
    assert {by_id[i].group for i in ("C1", "C2", "C3", "C4")} == {"g0-C1"}
    assert {by_id[i].group for i in ("C5", "C6")} == {"g0-C5"}


def test_members_past_the_small_byte_limit_stay_in_pairs(tmp_path: Path) -> None:
    rows = [_row("C1")] + [_row(f"C{i}").replace(f"title: row C{i}", "title: " + "w " * 1500) for i in range(2, 7)]
    m = _stage(tmp_path, rows)
    assert sorted(len(g) for g in m.fanout["groups"]) == [2, 2, 2]


def test_needs_slot_and_large_rows_stay_solo(tmp_path: Path) -> None:
    rows = [
        _row("C1", "  needs_slot: true\n"),
        _row("C2").replace("title: row C2", "title: " + "w " * 8000),
        _row("C3"),
        _row("C4"),
        _row("C5"),
    ]
    m = _stage(tmp_path, rows)
    by_id = {r.id: r for r in m.rows}
    assert by_id["C1"].group == "" and by_id["C2"].group == ""
    assert by_id["C3"].group == by_id["C4"].group == by_id["C5"].group != ""
    assert m.fanout["expectedAgents"] == 3


def test_rows_with_different_deps_or_waves_never_share_a_group(tmp_path: Path) -> None:
    rows = [
        _row("C1"),
        _row("C2"),
        _row("C3"),
        _row("C4", "  depends_on:\n    - chunk: C1\n      gate_kind: output-consumption-runtime\n"),
        _row("C5", "  depends_on:\n    - chunk: C2\n      gate_kind: output-consumption-runtime\n"),
        _row("C6", "  depends_on:\n    - chunk: C2\n      gate_kind: output-consumption-runtime\n"),
    ]
    m = _stage(tmp_path, rows)
    by_id = {r.id: r for r in m.rows}
    assert by_id["C4"].group == ""
    assert by_id["C5"].group == by_id["C6"].group != ""
    for g in {r.group for r in m.rows if r.group}:
        members = [r for r in m.rows if r.group == g]
        assert len({(r.wave, r.deps, r.agent_type, r.model) for r in members}) == 1


def test_fewer_than_three_rows_get_no_group(tmp_path: Path) -> None:
    m = _stage(tmp_path, [_row("C1"), _row("C2")])
    assert all(r.group == "" for r in m.rows)
    assert m.fanout["expectedAgents"] == 2


def _mod_row(rid: str, writes: list[str], extra: str = "") -> str:
    ws = "".join(f"    - {w}\n" for w in writes)
    return f"- id: {rid}\n  title: row {rid}\n  change_kind: code-edit\n  surface: {writes[0]}\n  writes:\n{ws}{extra}"


_DEP = "  depends_on:\n    - chunk: {d}\n      gate_kind: output-consumption-runtime\n"


def test_one_module_and_its_test_over_two_waves_is_one_agent(tmp_path: Path) -> None:
    mod, test = "pkg/widget.py", "pkg/tests/test_widget.py"
    m = _stage(
        tmp_path,
        [
            _mod_row("C1", [mod]),
            _mod_row("C2", [test], _DEP.format(d="C1")),
            _mod_row("C3", [mod, test], _DEP.format(d="C2")),
        ],
    )
    assert {r.wave for r in m.rows} == {0, 1, 2}
    assert {r.group for r in m.rows} == {"g0-C1"}
    assert m.fanout["expectedAgents"] == 1
    assert [sorted(g) for g in m.fanout["groups"]] == [["C1", "C2", "C3"]]


def test_one_module_group_leaves_a_needs_slot_row_solo(tmp_path: Path) -> None:
    mod = "pkg/widget.py"
    m = _stage(
        tmp_path,
        [_mod_row("C1", [mod]), _mod_row("C2", [mod], _DEP.format(d="C1")), _mod_row("C3", [mod], "  needs_slot: true\n")],
    )
    by_id = {r.id: r for r in m.rows}
    assert by_id["C1"].group == by_id["C2"].group == "g0-C1"
    assert by_id["C3"].group == ""
    assert m.fanout["expectedAgents"] == 2


def test_two_module_plan_keeps_per_wave_grouping(tmp_path: Path) -> None:
    m = _stage(
        tmp_path,
        [
            _mod_row("C1", ["pkg/a.py"]),
            _mod_row("C2", ["pkg/b.py"]),
            _mod_row("C3", ["pkg/a.py"], _DEP.format(d="C1")),
        ],
    )
    by_id = {r.id: r for r in m.rows}
    assert by_id["C1"].group == by_id["C2"].group == "g0-C1"
    assert by_id["C3"].group == ""
    assert m.fanout["expectedAgents"] == 2


def test_an_outside_row_between_two_members_refuses_the_one_agent_group(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import ManifestRow
    from coordinator_core.ops.dispatch_emit.ask_stage import _one_module_group

    def row(rid, writes, wave, deps=(), agent="coordinator:executor"):
        return ManifestRow(id=rid, agent_type=agent, model="sonnet", brief_path="", writes=tuple(writes), wave=wave, deps=tuple(deps))

    mod = ["pkg/widget.py"]
    flat = [row("C1", mod, 0), row("C2", mod, 1, ("C1",))]
    assert _one_module_group(flat, {}) == ("C1", "C2")
    slot = {"S1": {"needs_slot": True}}
    between = [row("C1", mod, 0), row("S1", mod, 1, ("C1",)), row("C2", mod, 2, ("S1",))]
    assert _one_module_group(between, slot) == ()
    after = [row("C1", mod, 0), row("C2", mod, 1, ("C1",)), row("S1", mod, 2, ("C2",))]
    assert _one_module_group(after, slot) == ("C1", "C2")
    mixed = [row("C1", mod, 0), row("C2", mod, 1, ("C1",), agent="coordinator:other")]
    assert _one_module_group(mixed, {}) == ()
