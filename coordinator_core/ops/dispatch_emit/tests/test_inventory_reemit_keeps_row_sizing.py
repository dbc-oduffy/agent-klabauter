"""Inventory mint, emit and `dispatch.reemit` keep each row's own plan sizing; a cross-plan sizing is refused before any byte is written."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import inventory_mint as im
from coordinator_core.ops.dispatch_emit import op as op_mod
from coordinator_core.ops.dispatch_emit import reemit
from coordinator_core.ops.dispatch_emit.tests.test_emit_wake_digest import _V5_FRAGMENT, _V5_STAGE_SCHEMAS
from coordinator_core.ops.dispatch_emit.tests.test_inventory_binds_sizing_per_row import (
    _PLANS,
    _emit,
    _install_belts,
    _repo,
)

pytestmark = pytest.mark.complete

_SPEC_LINE = re.compile(r"^Spec: (\S+) \(([^)]+)\)")


@pytest.fixture(autouse=True)
def _review_inputs(monkeypatch):
    monkeypatch.setattr(op_mod.review_mint_op, "load_fragment", lambda: _V5_FRAGMENT)
    monkeypatch.setattr(op_mod.review_mint_op, "load_stage_schemas", lambda: _V5_STAGE_SCHEMAS)


def _by_plan_map(script: str) -> dict:
    found = re.search(r"const _sizingByPlan = (\{.*?\});", script)
    assert found is not None
    return json.loads(found.group(1).replace("'", '"'))


def _row_plan_map(script: str) -> dict:
    found = re.search(r"const _rowPlan = (\{.*?\});", script)
    assert found is not None
    return json.loads(re.sub(r"(\w+):", r'"\1":', found.group(1).replace("'", '"')))


def test_mint_gives_each_row_its_own_plan_spec_line(tmp_path):
    _, inventory = _repo(tmp_path)
    rows = im.mint_rows(im.parse_chunk_table(inventory.read_text(encoding="utf-8")), inventory)

    owner = {}
    for row in rows:
        spec = _SPEC_LINE.match(row["body"])
        assert spec is not None, row["id"]
        owner[row["id"]] = spec.group(1)
    assert owner == {f"{prefix}{n}": plan for plan, (prefix, _) in _PLANS.items() for n in (1, 2)}


def test_emit_binds_every_row_to_its_own_plans_sizing(monkeypatch, tmp_path):
    repo, inventory = _repo(tmp_path)
    _install_belts(monkeypatch, tmp_path)
    out = repo / "run.workflow.mjs"
    assert _emit(repo, inventory, out) == cli_module.EXIT_OK
    script = out.read_text(encoding="utf-8")

    sizing_of = _by_plan_map(script)
    assert sizing_of == {plan: sizing for plan, (_, sizing) in _PLANS.items()}
    for row, plan in _row_plan_map(script).items():
        assert plan == next(p for p, (prefix, _) in _PLANS.items() if row.startswith(prefix))
        assert sizing_of[plan] == _PLANS[plan][1]


def test_reemit_carries_the_inventory_and_the_re_emit_keeps_each_rows_sizing(monkeypatch, tmp_path):
    repo, inventory = _repo(tmp_path)
    _install_belts(monkeypatch, tmp_path)
    emit_params = {"inventory_path": inventory.as_posix(), "target_root": repo.as_posix()}

    reply = reemit._handler({"params": emit_params}, repo / ".git")
    assert reply["ok"] is True, reply
    script = repo / reply["script_path"]
    assert script.is_file()
    spills = sorted((repo / "scratch" / "warp").glob("defer-params-*.headless.json"))
    assert len(spills) == 1
    carried = json.loads(spills[0].read_text(encoding="utf-8"))
    assert carried["inventory_path"] == inventory.as_posix()

    out = repo / "reemitted.workflow.mjs"
    assert _emit(repo, Path(carried["inventory_path"]), out) == cli_module.EXIT_OK
    assert _by_plan_map(out.read_text(encoding="utf-8")) == {plan: sizing for plan, (_, sizing) in _PLANS.items()}


def test_a_plan_naming_another_plans_sizing_record_is_refused_at_emit_naming_the_plan(monkeypatch, tmp_path, capsys):
    repo, inventory = _repo(tmp_path)
    _install_belts(monkeypatch, tmp_path)
    (repo / "state/sizings/a.yaml").write_text("plan: docs/plans/a.md\nestimate:\n  tshirt: M\n", encoding="utf-8")
    (repo / "state/sizings/b.yaml").write_text("plan: docs/plans/a.md\nestimate:\n  tshirt: M\n", encoding="utf-8")
    out = repo / "run.workflow.mjs"
    code = _emit(repo, inventory, out)
    err = capsys.readouterr().err

    assert code != cli_module.EXIT_OK
    assert "docs/plans/b.md" in err and "state/sizings/b.yaml" in err and "belongs to plan docs/plans/a.md" in err
    assert not out.exists()


def test_two_plans_sharing_one_sizing_record_are_refused_at_emit(monkeypatch, tmp_path, capsys):
    repo, inventory = _repo(tmp_path)
    _install_belts(monkeypatch, tmp_path)
    plan_b = repo / "docs/plans/b.md"
    plan_b.write_text(plan_b.read_text(encoding="utf-8").replace("state/sizings/b.yaml", "state/sizings/a.yaml"), encoding="utf-8")
    out = repo / "run.workflow.mjs"
    code = _emit(repo, inventory, out)
    err = capsys.readouterr().err

    assert code != cli_module.EXIT_OK
    assert "docs/plans/a.md" in err and "docs/plans/b.md" in err and "share sizing_object" in err
    assert not out.exists()


def test_a_missing_sizing_record_is_refused_at_emit(monkeypatch, tmp_path, capsys):
    repo, inventory = _repo(tmp_path)
    _install_belts(monkeypatch, tmp_path)
    (repo / "state/sizings/b.yaml").unlink()
    out = repo / "run.workflow.mjs"
    code = _emit(repo, inventory, out)

    assert code != cli_module.EXIT_OK
    assert "docs/plans/b.md" in capsys.readouterr().err
    assert not out.exists()
