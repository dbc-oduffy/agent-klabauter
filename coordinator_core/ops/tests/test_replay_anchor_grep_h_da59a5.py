"""Replay of R1: a grep -h anchor reads ready; an unevaluable anchor reads pulled/mechanical."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops import plan_prep_gate
from coordinator_core.ops import plan_readiness_verdict as prv
from coordinator_core.ops.tests.test_plan_prep_gate import _FM, _plan, _repo
from coordinator_core.roadmap import prep_gate as pg
from coordinator_core.roadmap.tests.test_prep_gate_anchor_dry_run import _commit

_FILE = "probe.py"
_PAT = "freshness_probe"


def _fixture(root: Path, command: str) -> str:
    (root / _FILE).write_text(f"def {_PAT}():\n    return 0\n", encoding="utf-8")
    _repo(root)
    _commit(root, _FILE)
    fm = _FM.replace(
        "statement: the op reports per class",
        "statement: \"`coordinator-invoke plan.prep_gate` reports per class; `python -m pytest tests/test_x.py` passes\"",
    ) + (
        "anchor_premises:\n"
        "  - id: AP1\n"
        "    claim: the probe module defines the function once\n"
        f"    check: {{command: \"{command}\", expect: \"1\"}}\n"
    )
    return _plan(root, frontmatter=fm)


def test_grep_h_anchor_passes_gate_and_reads_ready(tmp_path: Path) -> None:
    rel = _fixture(tmp_path, f"git grep -h -c {_PAT} HEAD -- {_FILE}")
    gate = plan_prep_gate._handler({"plan": rel}, tmp_path)
    assert gate["classes"]["ANCHOR"]["status"] == "PASS", gate["classes"]["ANCHOR"]
    assert gate["verdict"] == pg.PREPPED, gate
    out = prv._handler({"plan": rel}, tmp_path)
    assert out["verdict"] == "ready", out
    assert out["mechanical_repairs"] == [], out
    assert out["blocking"] == [], out


@pytest.mark.pending_fix
def test_unevaluable_anchor_routes_to_a_mechanical_repair(tmp_path: Path) -> None:
    rel = _fixture(tmp_path, f"git grep -c {_PAT} HEAD -- {_FILE} | wc -l")
    gate = plan_prep_gate._handler({"plan": rel}, tmp_path)
    assert gate["classes"]["ANCHOR"]["kind"] == "anchor-check-unevaluable", gate["classes"]["ANCHOR"]
    assert gate["verdict"] == pg.NOT_PREPPED, gate
    out = prv._handler({"plan": rel}, tmp_path)
    assert out["verdict"] == "pulled", out
    assert out["pull_class"] == "mechanical", out
    kinds = [r["kind"] for r in out["mechanical_repairs"]]
    assert kinds == ["anchor-check-unevaluable"], out
    assert "AP1" in str(out["mechanical_repairs"][0]), out
