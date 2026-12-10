"""emit-dispatch-workflow over the Workflow script cap: non-zero exit, automatic
whole-plan parts with distinct run ids, and refusal of an inventory outside the
repo's state/mise-inventory/."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import emit as emit_module
from coordinator_core.ops.dispatch_emit import inventory_mint as im
from coordinator_core.ops.dispatch_emit import op as op_mod
from coordinator_core.ops.dispatch_emit.tests.test_emit_wake_digest import (
    _V5_FRAGMENT,
    _V5_STAGE_SCHEMAS,
)
from coordinator_core.session.record_homes import home_dir, record_path

pytestmark = pytest.mark.complete

_RUN_ID = "20261002T000000-split"
_ITEMS = 8


@pytest.fixture(autouse=True)
def _review_inputs(monkeypatch):
    monkeypatch.setattr(op_mod.review_mint_op, "load_fragment", lambda: _V5_FRAGMENT)
    monkeypatch.setattr(op_mod.review_mint_op, "load_stage_schemas", lambda: _V5_STAGE_SCHEMAS)


def _repo_with_inventory(tmp_path, *, items: int = _ITEMS, deps_on_first: bool = False):
    (tmp_path / ".git").mkdir()
    inv_dir = Path(home_dir(str(tmp_path), "mise-inventory"))
    inv_dir.mkdir(parents=True)
    lines = []
    for i in range(1, items + 1):
        deps = "I1" if deps_on_first and i > 1 else "—"
        lines.append(
            f"| I{i} | `docs/plans/p{i}.md` | item {i} | `src/mod_{i}.py` | {deps} "
            f"| scoped pytest | S | queued |"
        )
    text = (
        f"---\nrun_id: {_RUN_ID}\n---\n\n## Chunk table\n\n"
        "| id | spec path | summary | footprint | deps | verification | complexity | disposition |\n"
        "|---|---|---|---|---|---|---|---|\n" + "\n".join(lines) + "\n"
    )
    inventory = inv_dir / f"{_RUN_ID}.md"
    inventory.write_text(text, encoding="utf-8")
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    sizings = tmp_path / "state" / "sizings"
    sizings.mkdir(parents=True, exist_ok=True)
    for i in range(1, items + 1):
        (plans / f"p{i}.md").write_text(
            f"---\ntitle: p{i}\nsizing_object: state/sizings/p{i}.yaml\n---\n\n# p{i}\n", encoding="utf-8"
        )
        (sizings / f"p{i}.yaml").write_text(
            f"plan: docs/plans/p{i}.md\nestimate:\n  tshirt: M\n", encoding="utf-8"
        )
    return inventory


def _argv(tmp_path, inventory, out_name="run.workflow.mjs"):
    return [
        "--inventory", str(inventory),
        "--out", str(tmp_path / out_name),
        "--repo-root", str(tmp_path),
    ]


def _script_size(path) -> int:
    return len(path.read_bytes())


def _cap_between_whole_and_part(tmp_path, monkeypatch) -> int:
    inventory = _repo_with_inventory(tmp_path)
    monkeypatch.setattr(emit_module, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    assert cli_module.main(_argv(tmp_path, inventory, "whole.workflow.mjs")) == 0
    whole = _script_size(tmp_path / "whole.workflow.mjs")
    params = {
        "inventory_path": str(inventory),
        "output_path": str(tmp_path / "half.workflow.mjs"),
        "inventory_part": [1, 2],
        "target_root": str(tmp_path),
    }
    op_mod._dispatch_emit(params, repo_root=tmp_path)
    half = _script_size(tmp_path / "half.workflow.mjs")
    assert half < whole
    return half + (whole - half) // 4


def test_plan_route_over_cap_exits_non_zero(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    plan = tmp_path / "p.md"
    plan.write_text(
        "---\n---\n\n# P\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: t\n  change_kind: script-edit\n  surface: a.py\n"
        "  writes: [a.py]\n```\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(emit_module, "_WORKFLOW_SCRIPT_BYTE_CAP", 100)

    rc = cli_module.main(
        ["--plan", str(plan), "--out", str(tmp_path / "p.workflow.mjs"), "--repo-root", str(tmp_path)]
    )

    assert rc == cli_module.EXIT_DATA_ERROR
    assert not (tmp_path / "p.workflow.mjs").exists()


def test_over_cap_inventory_is_split_into_parts_with_distinct_run_ids(tmp_path, monkeypatch, capsys):
    cap = _cap_between_whole_and_part(tmp_path, monkeypatch)
    monkeypatch.setattr(emit_module, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
    inventory = Path(record_path(str(tmp_path), "mise-inventory", f"{_RUN_ID}.md"))
    capsys.readouterr()

    rc = cli_module.main(_argv(tmp_path, inventory))

    assert rc == cli_module.EXIT_OK
    reply = json.loads(capsys.readouterr().out)
    assert [p["part"] for p in reply["parts"]] == ["1/2", "2/2"]
    inv_dir = inventory.parent
    spines = [inv_dir / f"{_RUN_ID}-p{i}.spine.md" for i in (1, 2)]
    assert all(s.is_file() for s in spines)
    rows = [
        {r["id"] for r in im.load_rows(s.read_text(encoding="utf-8")).rows}
        for s in spines
    ]
    assert rows[0].isdisjoint(rows[1])
    assert rows[0] | rows[1] == {f"I{i}" for i in range(1, _ITEMS + 1)}
    for i in (1, 2):
        script = tmp_path / f"{_RUN_ID}-p{i}.workflow.mjs"
        assert script.is_file() and _script_size(script) <= cap


def test_parts_of_an_existing_tranche_share_its_number(tmp_path):
    inventory = _repo_with_inventory(tmp_path)
    report: dict = {}
    sink: dict = {}
    im.mint_spine(str(inventory), row_budget=6, tranche_out=report, tranche_inventory_out=sink)
    tranche = sink["path"]
    tranche.write_text(sink["text"], encoding="utf-8")

    paths = []
    for index in (1, 2):
        part_sink: dict = {}
        _, spine_path = im.mint_spine(
            str(tranche), row_budget=6, part=(index, 2), tranche_inventory_out=part_sink
        )
        assert part_sink == {}
        paths.append(spine_path.name)

    assert paths == [f"{_RUN_ID}-t1-p1.spine.md", f"{_RUN_ID}-t1-p2.spine.md"]
    assert sorted(p.name for p in tranche.parent.glob("*-t*.md") if "spine" not in p.name) == [tranche.name]


def test_over_cap_tranche_parts_carry_one_tranche_number(tmp_path, monkeypatch, capsys):
    cap = _cap_between_whole_and_part(tmp_path, monkeypatch)
    monkeypatch.setattr(emit_module, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
    inventory = Path(record_path(str(tmp_path), "mise-inventory", f"{_RUN_ID}.md"))
    capsys.readouterr()

    rc = cli_module.main([*_argv(tmp_path, inventory), "--row-budget", "6"])

    assert rc == cli_module.EXIT_OK
    inv_dir = inventory.parent
    tranches = sorted(
        p.name for p in inv_dir.glob(f"{_RUN_ID}-t*.md") if ".spine" not in p.name and "-p" not in p.stem
    )
    spines = sorted(p.name for p in inv_dir.glob(f"{_RUN_ID}-t*-p*.spine.md"))
    assert len(tranches) == 1, tranches
    stem = tranches[0][: -len(".md")]
    assert spines == [f"{stem}-p1.spine.md", f"{stem}-p2.spine.md"]


def test_part_edge_onto_an_earlier_part_is_dropped(tmp_path, monkeypatch):
    inventory = _repo_with_inventory(tmp_path, deps_on_first=True)

    text, path = im.mint_spine(str(inventory), part=(2, 2))

    assert path.name == f"{_RUN_ID}-p2.spine.md"
    assert "chunk: I1" not in text
    assert "I8" in text


def _item_one_depends_on(inventory, dep):
    text = inventory.read_text(encoding="utf-8").replace("| item 1 | `src/mod_1.py` | —", f"| item 1 | `src/mod_1.py` | {dep}")
    inventory.write_text(text, encoding="utf-8")


def test_dependent_listed_before_its_predecessor_is_cut_into_a_later_part(tmp_path):
    inventory = _repo_with_inventory(tmp_path)
    _item_one_depends_on(inventory, "I8")

    first, _ = im.mint_spine(str(inventory), part=(7, _ITEMS))
    second, path = im.mint_spine(str(inventory), part=(_ITEMS, _ITEMS))

    assert "id: I8\n" in first and "id: I1\n" not in first
    assert "id: I1\n" in second and "chunk: I8" not in second
    assert path.name == f"{_RUN_ID}-p{_ITEMS}.spine.md"
    assert f"part_index: {_ITEMS}\npart_count: {_ITEMS}\n" in second
    assert f"part_index: 7\npart_count: {_ITEMS}\n" in first


def test_cycle_between_plan_items_is_the_only_part_refusal(tmp_path):
    inventory = _repo_with_inventory(tmp_path)
    _item_one_depends_on(inventory, "I8")
    clamped, _ = im.mint_spine(str(inventory), part=(1, _ITEMS + 5))
    assert f"part_count: {_ITEMS}\n" in clamped
    text = inventory.read_text(encoding="utf-8").replace("| item 8 | `src/mod_8.py` | —", "| item 8 | `src/mod_8.py` | I1")
    inventory.write_text(text, encoding="utf-8")

    with pytest.raises(im.InventoryPartError, match="cycle"):
        im.mint_spine(str(inventory), part=(1, 2))


def _rows_of_sizes(sizes):
    rows = []
    for item, n in zip("abcdefgh", sizes):
        for r in range(n):
            rows.append(
                {"id": f"{item}.C{r}", "title": "t", "surface": f"{item}{r}.py", "writes": [f"{item}{r}.py"],
                 "change_kind": "code-edit", "body": "b"}
            )
    return rows


def test_part_count_above_the_item_count_clamps_to_one_item_per_part():
    rows = _rows_of_sizes([1, 1, 1])
    ids = list("abc")

    parts = [[r["id"] for r in im.select_part(rows, ids, i, 99)] for i in (1, 2, 3)]

    assert parts == [["a.C0"], ["b.C0"], ["c.C0"]]
    with pytest.raises(im.InventoryPartError, match="holds no rows"):
        im.select_part(rows, ids, 4, 99)


def test_uneven_items_never_leave_a_part_empty_at_one_item_per_part():
    rows = _rows_of_sizes([10, 1, 1, 1])
    ids = list("abcd")

    parts = [[r["id"] for r in im.select_part(rows, ids, i, 4)] for i in (1, 2, 3, 4)]

    assert [len(p) for p in parts] == [10, 1, 1, 1]


def test_a_lone_item_over_the_cap_is_named_not_cut_into_more_parts(tmp_path, monkeypatch, capsys):
    inventory = _repo_with_inventory(tmp_path)
    monkeypatch.setattr(emit_module, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    op_mod._dispatch_emit(
        {
            "inventory_path": str(inventory),
            "output_path": str(tmp_path / "one.workflow.mjs"),
            "inventory_part": [1, _ITEMS],
            "target_root": str(tmp_path),
        },
        repo_root=tmp_path,
    )
    monkeypatch.setattr(emit_module, "_WORKFLOW_SCRIPT_BYTE_CAP", _script_size(tmp_path / "one.workflow.mjs") - 1)
    capsys.readouterr()

    rc = cli_module.main([*_argv(tmp_path, inventory), "--row-budget", "6"])

    assert rc == cli_module.EXIT_DATA_ERROR
    err = capsys.readouterr().err
    assert "alone composes to" in err and "cannot cut" not in err
    assert "plan item I" in err


def test_item_waiting_on_an_unemitted_chunk_is_in_no_part_and_accounted(tmp_path):
    rows = [
        {"id": "a.C1", "title": "t", "surface": "a.py", "writes": ["a.py"], "change_kind": "code-edit", "body": "b"},
        {"id": "b.C1", "title": "t", "surface": "b.py", "writes": ["b.py"], "change_kind": "code-edit", "body": "b",
         "depends_on": [{"chunk": "a.C9", "gate_kind": "output-consumption-runtime"}]},
        {"id": "c.C1", "title": "t", "surface": "c.py", "writes": ["c.py"], "change_kind": "code-edit", "body": "b",
         "depends_on": [{"chunk": "b.C1", "gate_kind": "output-consumption-runtime"}]},
        {"id": "d.C1", "title": "t", "surface": "d.py", "writes": ["d.py"], "change_kind": "code-edit", "body": "b"},
    ]
    held: dict = {}
    placed = [r["id"] for i in (1, 2) for r in im.select_part(rows, list("abcd"), i, 2, excluded_out=held)]

    assert sorted(placed) == ["a.C1", "d.C1"]
    assert set(held) == {"b", "c"} and "a.C9" in held["b"] and "depends on withheld item b" == held["c"]


def test_fire_with_split_fires_part_one_only(tmp_path, monkeypatch):
    import coordinator_core.ops.workflow_fire.fire as fire_module

    cap = _cap_between_whole_and_part(tmp_path, monkeypatch)
    monkeypatch.setattr(emit_module, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
    inventory = Path(record_path(str(tmp_path), "mise-inventory", f"{_RUN_ID}.md"))
    fired: list = []
    monkeypatch.setattr(fire_module, "fire_workflow", lambda path, **kw: fired.append(path) or {"fired": True})

    rc = cli_module.main([*_argv(tmp_path, inventory), "--fire"])

    assert rc == cli_module.EXIT_OK
    assert [Path(p).name for p in fired] == [f"{_RUN_ID}-p1.workflow.mjs"]


def test_inventory_outside_the_repo_is_refused(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    inventory = outside / "inv.md"
    inventory.write_text(
        textwrap.dedent(
            """\
            ---
            run_id: x
            ---

            ## Chunk table

            | id | spec path | summary | footprint | deps | verification | complexity | disposition |
            |---|---|---|---|---|---|---|---|
            | I1 | `docs/plans/p.md` | one | `a.py` | — | t | S | queued |
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    rc = cli_module.main(
        ["--inventory", str(inventory), "--out", str(repo / "x.workflow.mjs")]
    )

    assert rc == cli_module.EXIT_DATA_ERROR
    assert not (repo / "x.workflow.mjs").exists()
    assert not (outside / "x.spine.md").exists()


def test_terminal_commit_maps_a_part_spine_back_to_its_inventory(tmp_path):
    from coordinator_core.ops.dispatch_emit.plan_row_coding import source_rows_by_plan

    inventory = _repo_with_inventory(tmp_path)
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    (plans / "p8.md").write_text(
        "# p\n\n## Tasks\n\n```yaml plan-tasks\n- id: I8\n  title: t\n  surface: a.py\n```\n",
        encoding="utf-8",
    )
    text, spine = im.mint_spine(str(inventory), part=(2, 2))
    spine.write_text(text, encoding="utf-8")

    mapped = source_rows_by_plan(
        tmp_path, spine.relative_to(tmp_path).as_posix(), ["I8"]
    )

    assert mapped == {"docs/plans/p8.md": {"I8"}}
