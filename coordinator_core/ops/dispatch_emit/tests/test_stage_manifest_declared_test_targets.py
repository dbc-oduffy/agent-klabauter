"""StageManifest.declared_test_targets: plan-named pytest files are recorded apart from derived targets."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import ask_contract as c
from coordinator_core.ops.dispatch_emit.ask_stage import stage

PLAN_REL = "docs/plans/2026-10-01-declared-targets.md"


def _manifest(**kw):
    return c.StageManifest("scratch/warp/r", (), ("a.py",), "scratch/warp/r/req.json", **kw)


def _repo(tmp_path: Path, test_surface: str | None) -> Path:
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    plan = ["---", "deliverable_id: dlv-declared-abc123", "---", "# Declared", "", "## Problem", "", "x", "",
            "## Tasks", "", "```yaml plan-tasks", "- id: C1", "  title: row", "  change_kind: code-edit",
            "  surface: pkg/a.py", "  writes:", "    - pkg/a.py", "```", ""]
    if test_surface:
        plan += ["## Test surface", "", test_surface, ""]
    (tmp_path / PLAN_REL).write_text("\n".join(plan), encoding="utf-8", newline="\n")
    tests = tmp_path / "pkg" / "tests"
    tests.mkdir(parents=True)
    for name in ("test_a.py", "test_named.py"):
        (tests / name).write_text("", encoding="utf-8")
    return tmp_path


def test_round_trip_with_field():
    m = _manifest(declared_test_targets=("t/a.py",), test_targets=("t/a.py", "t/b.py"))
    out = json.loads(json.dumps(m.to_json()))
    assert out["declared_test_targets"] == ["t/a.py"]
    assert c.StageManifest.from_json(out) == m


def test_absent_or_null_key_reads_empty_and_empty_is_not_emitted():
    m = _manifest()
    assert "declared_test_targets" not in m.to_json()
    data = m.to_json()
    assert c.StageManifest.from_json(data).declared_test_targets == ()
    data["declared_test_targets"] = None
    assert c.StageManifest.from_json(data).declared_test_targets == ()


def test_staged_plan_naming_a_pytest_file_records_it_as_declared(tmp_path: Path):
    root = _repo(tmp_path, "Run `python -m pytest pkg/tests/test_named.py`.")
    m = stage(root, run_id="r1", plan_rel=PLAN_REL)
    assert m.declared_test_targets == ("pkg/tests/test_named.py",)
    assert m.test_targets == ("pkg/tests/test_named.py",)


def test_staged_plan_naming_none_leaves_derived_targets_unmarked(tmp_path: Path):
    root = _repo(tmp_path, None)
    m = stage(root, run_id="r1", plan_rel=PLAN_REL)
    assert m.declared_test_targets == ()
    assert "pkg/tests/test_a.py" in m.test_targets
