"""`plan-evidence-append`: only `--met` closes an EM leg; saying nothing or `--not-met` leaves it open."""

from __future__ import annotations

import asyncio
import importlib.util
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.em_leg_met import met_em_legs
from coordinator_core.ops.plan_tasks_mutate import _handler

pytestmark = pytest.mark.cadence

_TOOL = Path(__file__).resolve().parents[1] / "plan-evidence-append"
_PLAN = (
    "---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n"
    "- id: G\n  title: run\n  change_kind: verification\n  surface: scripts/run.sh\n"
    "  writes: []\n  em_run: true\n  body: |\n    Run it.\n```\n"
)


def _load():
    loader = SourceFileLoader("_plan_evidence_append", str(_TOOL))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("flags", "closed"), [([], False), (["--met"], True), (["--not-met"], False)]
)
def test_cli_closes_the_em_leg_only_on_met(tmp_path, monkeypatch, capsys, flags, closed):
    (tmp_path / ".git").mkdir()
    plan = tmp_path / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(_PLAN, encoding="utf-8", newline="\n")
    cli = _load()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.cc_invoke, "require_engine_on_path", lambda _file: None)
    monkeypatch.setattr(
        cli.cc_invoke,
        "route_mutation",
        lambda _op, params, _root, _legacy: asyncio.run(_handler(params, repo_root=tmp_path / ".git")),
    )

    assert cli.main(["--plan", "docs/plans/p.md", "--id", "G", "--text", "ran it", *flags]) == 0

    assert bool(met_em_legs(plan.read_text(encoding="utf-8"), plan)) is closed
    assert ("counts as met" if closed else "stays open") in capsys.readouterr().out
