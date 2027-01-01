"""Over-cap split inside one plan: the row-level cut `select_part(by_row=True)`, the part
chain that grows to it, the `no supported split exists` refusals, and `--exact-test`."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose_split
from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import emit as emit_module
from coordinator_core.ops.dispatch_emit import inventory_mint as im

pytestmark = pytest.mark.complete


def _row(rid, writes, deps=()):
    row = {"id": rid, "title": "t", "surface": writes[0], "writes": list(writes), "change_kind": "code-edit", "body": "b"}
    if deps:
        row["depends_on"] = [{"chunk": d, "gate_kind": "output-consumption-runtime"} for d in deps]
    return row


def _one_plan_rows():
    return [
        _row("P.C1", ["a.py"]),
        _row("P.C2", ["b.py"], deps=["P.C1"]),
        _row("P.C3", ["c.py"], deps=["P.C2"]),
        _row("P.C4", ["d.py"]),
    ]


def _parts(rows, ids, count, by_row):
    return [[r["id"] for r in im.select_part(rows, ids, i, count, by_row=by_row)] for i in range(1, count + 1)]


def test_one_plan_stays_whole_by_default_and_is_cut_between_its_rows_by_row():
    rows = _one_plan_rows()

    assert [r["id"] for r in im.select_part(rows, ["P"], 1, 4)] == ["P.C1", "P.C2", "P.C3", "P.C4"]
    with pytest.raises(im.InventoryPartError, match="holds no rows"):
        im.select_part(rows, ["P"], 2, 4)  # count clamps to the one item: part 2 is empty
    assert _parts(rows, ["P"], 4, True) == [["P.C1"], ["P.C2"], ["P.C3"], ["P.C4"]]


def test_by_row_part_keeps_every_predecessor_in_the_same_or_an_earlier_part():
    rows = _one_plan_rows()
    rows[0]["depends_on"] = [{"chunk": "P.C3", "gate_kind": "output-consumption-runtime"}]
    rows[2].pop("depends_on")

    parts = _parts(rows, ["P"], 2, True)

    part_of = {rid: n for n, ids in enumerate(parts) for rid in ids}
    assert part_of["P.C3"] <= part_of["P.C1"] and part_of["P.C1"] <= part_of["P.C2"]
    assert sorted(part_of) == ["P.C1", "P.C2", "P.C3", "P.C4"]


def test_by_row_drops_an_edge_onto_an_earlier_part_and_keeps_one_inside_the_part():
    rows = _one_plan_rows()

    second = im.select_part(rows, ["P"], 2, 2, by_row=True)
    first = im.select_part(rows, ["P"], 1, 2, by_row=True)

    assert [r["id"] for r in first] == ["P.C1", "P.C2"] and [r["id"] for r in second] == ["P.C3", "P.C4"]
    assert first[1]["depends_on"] == rows[1]["depends_on"]
    assert "depends_on" not in second[0]


def test_by_row_cycle_between_rows_is_refused():
    rows = [_row("P.C1", ["a.py"], deps=["P.C2"]), _row("P.C2", ["b.py"], deps=["P.C1"])]

    with pytest.raises(im.InventoryPartError, match="cycle"):
        im.select_part(rows, ["P"], 1, 2, by_row=True)


def test_by_row_rows_sharing_a_written_path_keep_table_order():
    rows = [
        _row("P.C1", ["shared.py"], deps=["P.C3"]),
        _row("P.C2", ["shared.py"]),
        _row("P.C3", ["other.py"]),
    ]

    parts = _parts(rows, ["P"], 3, True)

    flat = [rid for ids in parts for rid in ids]
    assert flat.index("P.C1") < flat.index("P.C2")


def test_by_row_shared_path_order_yields_to_a_declared_dependency():
    rows = [
        _row("P.C1", ["shared.py"], deps=["P.C2"]),
        _row("P.C2", ["shared.py"]),
    ]

    flat = [rid for ids in _parts(rows, ["P"], 2, True) for rid in ids]

    assert flat == ["P.C2", "P.C1"]


def test_by_row_excluded_rows_are_reported_by_plan_item():
    rows = [_row("P.C1", ["a.py"]), _row("Q.C1", ["b.py"], deps=["P.C9"])]
    held: dict = {}

    placed = [r["id"] for r in im.select_part(rows, ["P", "Q"], 1, 1, excluded_out=held, by_row=True)]

    assert placed == ["P.C1"] and set(held) == {"Q"}


def _patch_chain(monkeypatch, items, rows):
    calls: list = []
    monkeypatch.setattr(im, "placeable_items", lambda *_a, **_k: list(items))
    monkeypatch.setattr(im, "placeable_rows", lambda *_a, **_k: list(rows))

    def always_over(params, repo_root=None):
        calls.append(list(params["inventory_part"]))
        raise emit_module.ScriptOverCapError("over", script_size=2 * emit_module._WORKFLOW_SCRIPT_BYTE_CAP, row_count=3)

    monkeypatch.setattr(cli_module, "_dispatch_emit", always_over)
    return calls


def _over(size_factor=2):
    return emit_module.ScriptOverCapError(
        "over", script_size=size_factor * emit_module._WORKFLOW_SCRIPT_BYTE_CAP, row_count=3
    )


def test_part_chain_cuts_between_rows_when_one_item_per_part_is_still_over(tmp_path, monkeypatch):
    inv = tmp_path / "inv.md"
    inv.write_text("---\nrun_id: x\n---\n", encoding="utf-8")
    calls = _patch_chain(monkeypatch, ["P"], ["P.C1", "P.C2", "P.C3"])

    with pytest.raises(im.InventoryPartError, match="^no supported split exists: row P.C1 alone composes to") as exc:
        cli_module._emit_inventory_parts({"inventory_path": str(inv)}, tmp_path, _over(), False, {})

    assert calls[0] == [1, 1]
    assert [1, 2, True] in calls or [1, 3, True] in calls
    assert all(len(c) == 3 for c in calls[1:])
    assert "bytes" in str(exc.value)


def test_single_over_cap_row_says_no_supported_split_exists(tmp_path, monkeypatch):
    inv = tmp_path / "inv.md"
    inv.write_text("---\nrun_id: x\n---\n", encoding="utf-8")
    calls = _patch_chain(monkeypatch, ["P"], ["P"])

    with pytest.raises(im.InventoryPartError, match="no supported split exists: row P alone composes to .*plan item P"):
        cli_module._emit_inventory_parts({"inventory_path": str(inv)}, tmp_path, _over(), False, {})

    assert all(len(c) == 2 for c in calls)


def test_direct_plan_emit_over_cap_names_the_engine_ask(tmp_path, monkeypatch, capsys):
    (tmp_path / ".git").mkdir()
    plan = tmp_path / "p.md"
    plan.write_text(
        "---\n---\n\n# P\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: t\n  change_kind: script-edit\n  surface: a.py\n  writes: [a.py]\n```\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(emit_module, "_WORKFLOW_SCRIPT_BYTE_CAP", 100)

    rc = cli_module.main(["--plan", str(plan), "--out", str(tmp_path / "p.workflow.mjs"), "--repo-root", str(tmp_path)])

    assert rc == cli_module.EXIT_DATA_ERROR
    err = capsys.readouterr().err
    assert "coordinator:engine-ask" in err and "{sizing: <path>}" in err
    assert "--inventory" not in err


def test_every_split_refusal_starts_no_supported_split_exists():
    with pytest.raises(ask_compose_split.SplitRefused, match="^no supported split exists: "):
        ask_compose_split.split_over_cap("const t = _readStagedPrompt('p-gone');\n", {}, "state/x", cap=100)
    assert str(ask_compose_split.SplitRefused("no supported split exists: x")).count("no supported split exists") == 1


def test_exact_test_flag_is_repeatable_and_reaches_dispatch_emit(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    plan = tmp_path / "p.md"
    plan.write_text(
        "---\n---\n\n# P\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: t\n  change_kind: script-edit\n  surface: a.py\n  writes: [a.py]\n```\n",
        encoding="utf-8",
    )
    seen: list = []
    monkeypatch.setattr(cli_module, "_dispatch_emit", lambda params, repo_root=None: seen.append(params) or {"ok": False})

    cli_module.main(
        ["--plan", str(plan), "--repo-root", str(tmp_path), "--exact-test", "tests/a.py", "--exact-test", "tests/b.py::t"]
    )

    assert seen and seen[0]["exact_tests"] == ["tests/a.py", "tests/b.py::t"]
