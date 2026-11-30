"""Replay of the missed sparse judge through review_inputs, the composed judge prompt and plan.prep_gate."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import falsifier_integrity_phase as fip
from coordinator_core.ops.dispatch_emit.ask_compose import _sizing_pm_verbatims
from coordinator_core.ops.dispatch_emit.emit import _judge_coverage_report
from coordinator_core.ops.review_mint.execute_review import criterion_judge_parts
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _judge_review
from coordinator_core.roadmap import prep_gate as pg
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling
from coordinator_core.verify_coverage.contract import SCOPE_SMALLER_THAN_REQUIREMENT

PM_WORDS = "grading is always dense"
MISSED_SITE = "mcp_server/batch_capture/likeness_score.py"
PLAN_REL = "docs/plans/2026-11/sparse-replay.md"
SIZING_REL = "state/sizings/2026-11/sparse-replay.yaml"
INSTRUMENT_REL = "tools/likeness-prototype/sparse_gate_inventory.py"

_SPARSE_SETTER = "set_sparse_status(FAILED_SPARSE)"

_INSTRUMENT = (
    '"""Audit: every sparse judge sets a dense status."""\n'
    "import re\n"
    'ROOTS = ("gpu_sidecar", "tools/likeness-prototype")\n'
    "{match}"
    "\n"
    "def main():\n"
    "    return 0\n"
)

_PLAN = """---
sizing_object: {sizing}
prime_exit_criterion:
  falsifier:
    how: python {instrument}
    expected_when_true: exit 0 and no sparse judge reachable
    requirement_scope:
      sites_command: grep -rl FAILED_SPARSE gpu_sidecar tools mcp_server
      roots:
        - gpu_sidecar
        - tools/likeness-prototype
        - mcp_server
---
# Sparse replay plan
"""


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _tree(root: Path, *, instrument_match: str = "") -> None:
    _write(root, "gpu_sidecar/sparse_rate.py", f"{_SPARSE_SETTER}\n")
    _write(root, "tools/likeness-prototype/rate.py", f"{_SPARSE_SETTER}\n")
    _write(root, MISSED_SITE, f"def score():\n    {_SPARSE_SETTER}\n")
    _write(root, INSTRUMENT_REL, _INSTRUMENT.format(match=instrument_match))
    _write(root, PLAN_REL, _PLAN.format(sizing=SIZING_REL, instrument=INSTRUMENT_REL))
    _write(
        root,
        SIZING_REL,
        "requirement_register:\n  rows:\n    - id: R1\n      anchor: pm_verbatims\n"
        f"      source_text: '{PM_WORDS}'\n",
    )


def _review_input(root: Path) -> fip.ReviewInput:
    inputs = fip.review_inputs([PLAN_REL], repo_root=root, report_dir=root / "scratch" / "reports")
    assert len(inputs) == 1
    return inputs[0]


def test_review_inputs_names_the_site_the_instrument_roots_miss(tmp_path):
    _tree(tmp_path)
    report = _review_input(tmp_path).coverage_report
    assert report is not None
    assert report["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    assert report["missed_sites"] == [MISSED_SITE]
    assert report["instrument_roots"] == ["gpu_sidecar", "tools/likeness-prototype"]


def test_the_armed_falsifier_spec_carries_the_coverage_red_as_a_fired_tell(tmp_path):
    _tree(tmp_path)
    (spec,) = fip.review_specs([_review_input(tmp_path)])
    result = json.loads(spec.prompt)
    assert result["verdict"] == "BROKEN"
    assert {"tell": SCOPE_SMALLER_THAN_REQUIREMENT, "status": "FIRED"} in result["tells"]


def test_a_match_rule_that_skips_a_site_the_roots_reach_is_the_same_red(tmp_path):
    _tree(tmp_path, instrument_match='JUDGE_NAME_MATCH = r"only_this_judge_name"\n')
    report = _review_input(tmp_path).coverage_report
    assert report is not None
    assert report["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    assert "gpu_sidecar/sparse_rate.py" in report["missed_sites"]


def test_an_instrument_reaching_every_site_is_covered(tmp_path):
    _tree(tmp_path)
    _write(
        tmp_path,
        INSTRUMENT_REL,
        _INSTRUMENT.format(match="").replace(
            '("gpu_sidecar", "tools/likeness-prototype")',
            '("gpu_sidecar", "tools/likeness-prototype", "mcp_server")',
        ),
    )
    report = _review_input(tmp_path).coverage_report
    assert report is not None
    assert report["verdict"] == "COVERED"
    assert report["missed_sites"] == []


def test_the_composed_judge_prompt_carries_the_pm_verbatim_and_the_coverage_red(tmp_path):
    _tree(tmp_path)
    plan_text = (tmp_path / PLAN_REL).read_text(encoding="utf-8")
    falsifier = {"how": f"python {INSTRUMENT_REL}", "expected_when_true": "exit 0"}
    coverage = _judge_coverage_report(plan_text, falsifier, tmp_path)
    assert coverage is not None and coverage["verdict"] == SCOPE_SMALLER_THAN_REQUIREMENT
    verbatims = _sizing_pm_verbatims(str(tmp_path), SIZING_REL)
    assert verbatims == [("R1", PM_WORDS)]
    parts = criterion_judge_parts(
        _judge_review(),
        stage_schemas={**_STAGE_SCHEMAS, "judge-result": {"type": "object"}},
        plan_path=PLAN_REL,
        run_base_sha="a" * 40,
        coverage_report=coverage,
        pm_verbatims=verbatims,
    )
    assert parts is not None
    assert f"PM verbatim (R1):\n{PM_WORDS}" in parts.prompt
    assert "Search the whole tree" in parts.prompt
    assert f"coverage_report: {json.dumps(coverage, sort_keys=True)}" in parts.prompt
    assert MISSED_SITE in parts.prompt


def _seed_ruling(root: Path) -> None:
    (root / ".git").mkdir(exist_ok=True)
    store.append(
        root,
        Ruling(
            id="grading-always-dense",
            pm_turn=f"{SIZING_REL} R1",
            scope=("likeness", "grading"),
            text=PM_WORDS,
            recorded="2026-11-21",
        ),
    )


_DEFERRING_PLAN = """---
title: deferral replay
---
# Plan

Likeness grading density is out of scope here and is left to a follow-up ask.
"""


def test_prep_gate_refuses_a_plan_deferring_an_accepted_ruling_to_a_follow_up_ask(tmp_path):
    _seed_ruling(tmp_path)
    _write(tmp_path, PLAN_REL, _DEFERRING_PLAN)
    out = pg.gate_plan(tmp_path, tmp_path / PLAN_REL)
    rulings = out["classes"]["RULINGS"]
    assert rulings["status"] == "DEFECT"
    assert rulings["kind"] == pg.RULINGS_KIND
    assert "grading-always-dense" in rulings["detail"]
    assert f'"{PM_WORDS}"' in rulings["detail"]


def test_prep_gate_passes_the_same_plan_once_a_task_row_does_what_the_ruling_orders(tmp_path):
    _seed_ruling(tmp_path)
    _write(
        tmp_path,
        PLAN_REL,
        _DEFERRING_PLAN
        + "\n```yaml plan-tasks\n- id: C1\n  traces_to_brief: grading-always-dense\n  body: grade densely\n```\n",
    )
    assert pg.gate_plan(tmp_path, tmp_path / PLAN_REL)["classes"]["RULINGS"]["status"] == "PASS"


@pytest.mark.parametrize("phrase", ["a follow-up ask", "a follow-up plan", "a separate ask"])
def test_every_follow_up_phrase_family_is_refused(tmp_path, phrase):
    _seed_ruling(tmp_path)
    _write(tmp_path, PLAN_REL, f"# Plan\n\nLikeness grading density: settle it in {phrase}.\n")
    assert pg.gate_plan(tmp_path, tmp_path / PLAN_REL)["classes"]["RULINGS"]["status"] == "DEFECT"
