"""Replay of run 992353: a valid `git grep -c PAT <sha> -- FILE` anchor passes prep untouched."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import _anchor_check, plan_prep_gate
from coordinator_core.ops import plan_readiness_verdict as prv
from coordinator_core.ops.tests.test_plan_prep_gate import _FM, _plan, _repo
from coordinator_core.roadmap import prep_gate as pg
from coordinator_core.roadmap.tests.test_prep_gate_anchor_dry_run import _commit

_FILE = "probe.py"
_PAT = "freshness_probe"


def _head(root: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _fixture(root: Path, expect_for) -> str:
    (root / _FILE).write_text(f"def {_PAT}():\n    return 0\n", encoding="utf-8")
    _repo(root)
    _commit(root, _FILE)
    sha = _head(root)
    fm = _FM.replace(
        "statement: the op reports per class",
        "statement: \"`coordinator-invoke plan.prep_gate` reports per class; `python -m pytest tests/test_x.py` passes\"",
    ) + (
        "anchor_premises:\n"
        "  - id: AP1\n"
        "    claim: the probe module defines the function once\n"
        f"    check: {{command: \"git grep -c {_PAT} {sha} -- {_FILE}\", expect: \"{expect_for(sha)}\"}}\n"
    )
    return _plan(root, frontmatter=fm)


@pytest.mark.parametrize("expect_for", [lambda sha: "1", lambda sha: f"{sha}:{_FILE}:1"], ids=["integer", "git-printed"])
def test_git_form_anchor_passes_prep_untouched(tmp_path: Path, expect_for) -> None:
    rel = _fixture(tmp_path, expect_for)
    before = (tmp_path / rel).read_bytes()
    gate = plan_prep_gate._handler({"plan": rel}, tmp_path)
    assert gate["classes"]["ANCHOR"]["status"] == "PASS", gate["classes"]["ANCHOR"]
    assert gate["verdict"] == pg.PREPPED, gate
    out = prv._handler({"plan": rel}, tmp_path)
    assert out["verdict"] == "ready", out
    assert out["mechanical_repairs"] == [], out
    assert (tmp_path / rel).read_bytes() == before


def test_git_printed_expect_with_wrong_count_still_mismatches(tmp_path: Path) -> None:
    rel = _fixture(tmp_path, lambda sha: f"{sha}:{_FILE}:2")
    gate = plan_prep_gate._handler({"plan": rel}, tmp_path)
    assert gate["classes"]["ANCHOR"]["status"] != "PASS", gate["classes"]["ANCHOR"]


def test_unevaluable_remedy_quotes_grammar() -> None:
    fields = pg._repair_fields("DEFECT", "anchor-check-unevaluable", "AP1 detail")
    assert fields["mechanical"] is True
    assert _anchor_check.GRAMMAR in fields["repair"], fields["repair"]
    assert "left as written" in fields["repair"]
