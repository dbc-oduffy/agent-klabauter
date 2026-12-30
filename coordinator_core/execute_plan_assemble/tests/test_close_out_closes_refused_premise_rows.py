"""close_out_and_stamp closes an open row whose premise is recorded false, once no open row depends on it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

import coordinator_core.execute_plan_assemble.close_out_and_stamp as coas
from coordinator_core.execute_plan_assemble.tests.test_close_out_codes_earlier_fire_checkpoint_rows import (
    _HEAD,
    PLAN,
    _commit,
    _git,
    _row,
)
from coordinator_core.frontmatter.body_blocks import locate_fenced_block
from coordinator_core.ops.dispatch_emit.spine_read import read_spine
from coordinator_core.ops.plan_tasks_mutate import evidence_sidecar_path

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _after(row: str, dep: str, kind: str) -> str:
    edge = f"  depends_on:\n  - chunk: {dep}\n    gate_kind: {kind}\n    note: n\n"
    return row.replace("  deferred: false\n", "  deferred: false\n  writes: [src/x.py]\n" + edge)


def _repo(root: Path, verdict: str | None, *, dependent: bool = False) -> Path:
    _git(root, "init", "-q")
    base = _commit(root, "base")
    rows = _row("C1", base) + _after(_row("C2"), "C1", "epistemic-premise")
    if dependent:
        rows += _after(_row("D3"), "C2", "output-consumption-runtime")
    plan = root / PLAN
    plan.write_text(_HEAD + rows + "```\n", encoding="utf-8", newline="\n")
    if verdict:
        evidence_sidecar_path(plan).write_text(
            yaml.safe_dump({"premises": {"C1": {"verdict": verdict, "ref": "docs/x/c1.md", "recorded_at": "t"}}}),
            encoding="utf-8", newline="\n",
        )
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed plan")
    return plan


def _spine(plan: Path) -> dict:
    return {r["id"]: r for r in yaml.safe_load(locate_fenced_block(plan.read_text(encoding="utf-8")).body)}


def _close(root: Path, **kw) -> dict:
    code, out = coas.close_out_and_stamp(PLAN, repo_root=root, **kw)
    assert code == coas.EXIT_OK, out
    return out


def test_a_row_whose_premise_is_recorded_no_closes_and_the_plan_can_finish(tmp_path):
    plan = _repo(tmp_path, "no")
    out = _close(tmp_path)
    assert out["premise_rows_closed"] == ["C2"]
    assert out["open_chunk_ids"] == [] and out["status_target"] == "implemented", out["message"]
    c2 = _spine(plan)["C2"]
    assert c2["disposition"] == "wont_do"
    assert c2["premise_close"] == {"chunk": "C1", "verdict": "no", "ref": "docs/x/c1.md"}
    committed = subprocess.run(
        ["git", "-C", str(tmp_path), "show", f"HEAD:{PLAN}"], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    assert "premise_close" in committed


@pytest.mark.parametrize("verdict", [None, "yes", "widened"])
def test_any_other_verdict_leaves_the_row_open(tmp_path, verdict):
    plan = _repo(tmp_path, verdict)
    out = _close(tmp_path)
    assert "premise_rows_closed" not in out and out["open_chunk_ids"] == ["C2"]
    assert _spine(plan)["C2"]["disposition"] == "open"


def test_a_refused_row_an_open_row_depends_on_stays_open_so_the_dependent_is_not_dispatched(tmp_path):
    plan = _repo(tmp_path, "no", dependent=True)
    out = _close(tmp_path)
    assert "premise_rows_closed" not in out and out["open_chunk_ids"] == ["C2", "D3"]
    assert [r.id for r in read_spine(plan)] == []


def test_a_dry_run_reports_the_close_and_writes_nothing(tmp_path):
    plan = _repo(tmp_path, "no")
    before = plan.read_bytes()
    out = _close(tmp_path, dry_run=True)
    assert out["premise_rows_closed"] == ["C2"] and out["status_target"] == "implemented"
    assert plan.read_bytes() == before
