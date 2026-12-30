"""Inventory emit binds each row's sizing from its own plan's sizing_object, and refuses at emit a plan without one."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import emit as emit_module
from coordinator_core.ops.dispatch_emit import op as op_mod
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate_op
from coordinator_core.ops.dispatch_emit import research_belts
from coordinator_core.ops.dispatch_emit.tests.test_emit_research_belts import _plugin
from coordinator_core.ops.dispatch_emit.tests.test_emit_wake_digest import _V5_FRAGMENT, _V5_STAGE_SCHEMAS
from coordinator_core.session.record_homes import home_dir

pytestmark = [pytest.mark.complete, pytest.mark.usefixtures("readable_compose")]

_RUN_ID = "20261209T000000-sizing"
_HEADER = (
    "| id | spec path | summary | footprint | deps | verification | complexity | disposition |\n"
    "|---|---|---|---|---|---|---|---|\n"
)
_PLANS = {
    "docs/plans/a.md": ("A", "state/sizings/a.yaml"),
    "docs/plans/b.md": ("B", "state/sizings/b.yaml"),
}


@pytest.fixture(autouse=True)
def _review_inputs(monkeypatch):
    monkeypatch.setattr(op_mod.review_mint_op, "load_fragment", lambda: _V5_FRAGMENT)
    monkeypatch.setattr(op_mod.review_mint_op, "load_stage_schemas", lambda: _V5_STAGE_SCHEMAS)


def _plan_text(prefix: str, sizing: str | None) -> str:
    rows = "\n".join(
        f"- id: {prefix}{n}\n  title: row {prefix}{n}\n  change_kind: script-edit\n  surface: Source/{prefix}{n}.py\n"
        f"  writes: [Source/{prefix}{n}.py]\n  disposition: open\n  body: |\n    Deliver {prefix}{n}.\n"
        for n in (1, 2)
    )
    sizing_line = f"sizing_object: {sizing}\n" if sizing else ""
    return (
        f"---\ntitle: \"Plan {prefix}\"\nstatus: certified\n{sizing_line}"
        "prime_exit_criterion:\n  statement: the probe passes\n  falsifier:\n"
        "    how: python -m pytest tests/test_probe.py\n    baseline_output: RED at base\n"
        "    expected_when_true: GREEN\n---\n\n# Plan\n\n## Goal\n\nDeliver.\n\n"
        f"## Tasks\n\n```yaml plan-tasks\n{rows}\n```\n"
    )


def _footprint(prefix: str, n: int) -> str:
    """Seven written files per row: too much work for the chunk shaper to merge two rows into one."""
    return ", ".join(f"`Source/{prefix}{n}_{k}.py`" for k in range(7))


def _repo(tmp_path: Path, *, sized: tuple[str, ...] = tuple(_PLANS)) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    git_setup.run(["git", "init", "-q", str(repo)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    lines = []
    for plan, (prefix, sizing) in _PLANS.items():
        path = repo / plan
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_plan_text(prefix, sizing if plan in sized else None), encoding="utf-8", newline="\n")
        (repo / sizing).parent.mkdir(parents=True, exist_ok=True)
        (repo / sizing).write_text("estimate:\n  tshirt: M\n", encoding="utf-8", newline="\n")
        lines += [
            f"| {prefix}{n} | `{plan}` | row {prefix}{n} | {_footprint(prefix, n)} | — | scoped pytest | S | queued |"
            for n in (1, 2)
        ]
    inv_dir = Path(home_dir(str(repo), "mise-inventory"))
    inv_dir.mkdir(parents=True)
    inventory = inv_dir / f"{_RUN_ID}.md"
    inventory.write_text(
        f"---\nrun_id: {_RUN_ID}\nstart_sha: {'a' * 40}\n---\n\n## Chunk table\n\n{_HEADER}" + "\n".join(lines) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return repo, inventory


def _install_belts(monkeypatch, tmp_path: Path) -> None:
    plugin = _plugin(tmp_path, "alpha-plug")
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [plugin])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)


def _emit(repo: Path, inventory: Path, out: Path) -> int:
    return cli_module.main(["--inventory", str(inventory), "--out", str(out), "--repo-root", str(repo)])


def test_a_two_plan_inventory_binds_each_plans_sizing_and_passes_the_gate(monkeypatch, tmp_path):
    repo, inventory = _repo(tmp_path)
    _install_belts(monkeypatch, tmp_path)
    out = repo / "run.workflow.mjs"
    assert _emit(repo, inventory, out) == cli_module.EXIT_OK
    script = out.read_text(encoding="utf-8")

    assert "const _sizingRel = '';" not in script and "let _sizingRel = '';" not in script
    by_plan = re.search(r"const _sizingByPlan = (\{.*?\});", script).group(1)
    assert json.loads(by_plan.replace("'", '"')) == {plan: sizing for plan, (_, sizing) in _PLANS.items()}
    legs = re.findall(r"_sizingRel = _sizingByPlan\['([^']+)'\];\n\s*if \(!_halted && _runId\) \{\n\s*const _beltPre", script)
    assert legs == list(_PLANS)
    run_ids = re.findall(r"'/state/warp/' \+ '([^']+)'\)\) \+ '/pre-planning/'", script)
    assert run_ids == ["run-a", "run-b"]

    providers = [{"plugin": "alpha-plug", "agent_type": "alpha-plug:scout"}]
    for plan, run_id in zip(_PLANS, run_ids):
        reply = gate_op._gate(
            {"run_id": run_id, "slot": "pre-planning", "providers": providers, "sizing": _PLANS[plan][1]}, repo
        )
        assert "sizing is required" not in json.dumps(reply)
    unsized = gate_op._gate({"run_id": run_ids[0], "slot": "pre-planning", "providers": providers, "sizing": ""}, repo)
    assert "sizing is required for pre-planning" in json.dumps(unsized)


def test_each_halt_record_takes_the_halting_rows_own_plan_sizing(monkeypatch, tmp_path):
    repo, inventory = _repo(tmp_path)
    _install_belts(monkeypatch, tmp_path)
    out = repo / "run.workflow.mjs"
    assert _emit(repo, inventory, out) == cli_module.EXIT_OK
    script = out.read_text(encoding="utf-8")

    assert "sizing: _sizingByPlan[_rowPlan[id]] ?? null, run_id: typeof _runId" in script
    assert "sizing: _sizingByPlan[[..._haltedPlans][0]] ?? null, run_id: _runId" in script
    assert "sizing: typeof _sizingRel === 'undefined' ? null : _sizingRel, run_id" not in script


def test_an_inventory_row_without_a_sizing_object_is_refused_at_emit_naming_the_plan(monkeypatch, tmp_path, capsys):
    repo, inventory = _repo(tmp_path, sized=("docs/plans/a.md",))
    _install_belts(monkeypatch, tmp_path)
    out = repo / "run.workflow.mjs"
    code = _emit(repo, inventory, out)
    err = capsys.readouterr().err

    assert code != cli_module.EXIT_OK
    assert "docs/plans/b.md" in err and "sizing_object" in err
    assert "docs/plans/a.md" not in err.replace("docs/plans/b.md", "")
    assert not out.exists()


def test_a_cross_plan_sizing_is_never_borrowed(monkeypatch, tmp_path):
    repo, inventory = _repo(tmp_path)
    _install_belts(monkeypatch, tmp_path)
    plans = list(_PLANS)
    run_ids = emit_module.inventory_belt_run_ids(None, None, plans)
    assert len(set(run_ids.values())) == 2
    out = repo / "run.workflow.mjs"
    assert _emit(repo, inventory, out) == cli_module.EXIT_OK
    script = out.read_text(encoding="utf-8")

    for plan, (_, sizing) in _PLANS.items():
        leg = re.search(
            rf"_sizingRel = _sizingByPlan\['{re.escape(plan)}'\];.*?/state/warp/' \+ '([^']+)'\)\) \+ '/pre-planning/'",
            script,
            re.S,
        )
        assert leg is not None and leg.group(1) == f"run-{plan.rsplit('/', 1)[1][0]}"
        assert f"'{plan}': '{sizing}'" in script or f'"{plan}": "{sizing}"' in script


def test_a_single_plan_emit_keeps_its_script_global_sizing(monkeypatch, tmp_path):
    repo, _ = _repo(tmp_path)
    _install_belts(monkeypatch, tmp_path)
    out = repo / "plan.workflow.mjs"
    plan = repo / "docs/plans/a.md"
    assert cli_module.main(["--plan", str(plan), "--out", str(out), "--repo-root", str(repo)]) == cli_module.EXIT_OK
    script = out.read_text(encoding="utf-8")
    assert "const _sizingRel = 'state/sizings/a.yaml';" in script
    assert "_sizingByPlan" not in script
