"""A no-op refire re-measures the plan's test targets; a no-edit matched-head row gets an automatic test-leg verdict."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.testing import git_setup
from coordinator_core.ops import dispatch_test_leg
from coordinator_core.ops.dispatch_emit import refire_noop
from coordinator_core.win_portability import no_console_creationflags

PLAN_REL = "docs/plans/p.md"
TEST_PATH = "pkg/tests/test_thing.py"
PLAN = f"""---
plan_id: pln-noop
---
# P

```yaml plan-tasks
- id: C1
  title: t
  writes:
  - pkg/thing.py
  - {TEST_PATH}
```
"""


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()


@pytest.fixture
def world(tmp_path: Path):
    root = tmp_path / "repo"
    (root / "docs" / "plans").mkdir(parents=True)
    (root / PLAN_REL).write_text(PLAN, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "add", ".")
    _git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "seed")
    run = root / "state" / "warp" / "warp-x"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({"plan_id": "pln-noop", "rows": []}), encoding="utf-8")
    (run / "resume.json").write_text(json.dumps({"resume_plan_rel": PLAN_REL}), encoding="utf-8")
    return root, run, _git(root, "rev-parse", "HEAD")


def test_a_manifest_with_no_spine_takes_its_targets_from_the_resume_plan(world) -> None:
    root, run, _ = world
    assert dispatch_test_leg._plan_test_targets(run / "manifest.json", root) == [TEST_PATH]


def test_a_manifest_and_no_resume_plan_falls_back_to_its_own_targets(world) -> None:
    root, run, _ = world
    (run / "resume.json").unlink()
    (run / "manifest.json").write_text(json.dumps({"plan_id": "p", "declared_test_targets": ["a/tests/test_a.py"]}), encoding="utf-8")
    assert dispatch_test_leg._plan_test_targets(run / "manifest.json", root) == ["a/tests/test_a.py"]


def test_a_manifest_with_nothing_else_uses_the_landed_test_paths(world) -> None:
    root, run, _ = world
    (run / "resume.json").unlink()
    (run / "manifest.json").write_text(
        json.dumps({"plan_id": "p", "review_declared_paths": ["pkg/x.py", "pkg/tests/test_x.py"]}), encoding="utf-8"
    )
    assert dispatch_test_leg._plan_test_targets(run / "manifest.json", root) == ["pkg/tests/test_x.py"]


def test_a_plan_file_still_reads_its_own_spine(world) -> None:
    root, _, _ = world
    assert dispatch_test_leg._plan_test_targets(root / PLAN_REL) == [TEST_PATH]


def test_the_refusal_for_a_spineless_manifest_names_the_plan_tests_never_no_slices(world, monkeypatch) -> None:
    root, run, sha = world
    monkeypatch.setattr(dispatch_test_leg, "_RUN_LEG", lambda r, p, t: {"status": "pass", "tests_run": 0})
    with pytest.raises(CallerFacingValidationError) as err:
        dispatch_test_leg._test_leg(
            {"plan_path": str((run / "manifest.json").relative_to(root)), "run_base_sha": sha, "wait": True}, repo_root=root / ".git"
        )
    text = str(err.value)
    assert text.startswith("dispatch.test_leg:") and TEST_PATH in text and "no slices" not in text


def _row():
    return {"id": "S1"}


def test_a_no_edit_matched_head_row_gets_a_recorded_verdict() -> None:
    recorded: list = []
    out = refire_noop.matched_head_leg(
        _row(), outcome="PARTIAL", edited_paths=[], matches_head=True, targets=[TEST_PATH],
        run_leg=lambda t: {"tests_run": 4, "tests_failed": 0, "targets": t},
        record_verdict=lambda r: recorded.append(r) or {"test_verdict": "pass"},
    )
    assert out == {"ran": True, "row": "S1", "reason": None, "verdict": "pass"}
    assert recorded[0]["targets"] == [TEST_PATH]


@pytest.mark.parametrize(
    "kwargs,fragment",
    [
        ({"outcome": "BLOCKED"}, "not DONE or PARTIAL"),
        ({"edited_paths": ["pkg/thing.py"]}, "made edits"),
        ({"matches_head": False}, "does not match HEAD"),
        ({"targets": []}, "no test targets"),
    ],
)
def test_an_ineligible_row_runs_no_leg(kwargs, fragment) -> None:
    base = {"outcome": "DONE", "edited_paths": [], "matches_head": True, "targets": [TEST_PATH]}
    ran: list = []
    out = refire_noop.matched_head_leg(
        _row(), **{**base, **kwargs}, run_leg=lambda t: ran.append(t) or {"tests_run": 1}, record_verdict=lambda r: {}
    )
    assert out["ran"] is False and fragment in out["reason"] and ran == []


def test_a_leg_that_measured_nothing_or_raised_is_never_recorded_as_a_pass() -> None:
    recorded: list = []
    common = dict(outcome="DONE", edited_paths=[], matches_head=True, targets=[TEST_PATH], record_verdict=recorded.append)
    zero = refire_noop.matched_head_leg(_row(), run_leg=lambda t: {"tests_run": 0}, **common)
    boom = refire_noop.matched_head_leg(_row(), run_leg=lambda t: 1 / 0, **common)
    assert zero["ran"] is False and "measured no test" in zero["reason"]
    assert boom["ran"] is False and "failed" in boom["reason"]
    assert recorded == []


def _commit_test_file(root: Path) -> str:
    (root / TEST_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / TEST_PATH).write_text("def test_x():\n    assert True\n", encoding="utf-8")
    _git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "add", ".")
    _git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "tests")
    return _git(root, "rev-parse", "HEAD")


def test_the_production_test_leg_op_runs_the_matched_head_leg_and_returns_its_verdict(world, monkeypatch) -> None:
    root, run, _ = world
    base = _git(root, "rev-parse", "HEAD")
    _commit_test_file(root)
    measured: list = []

    def leg(r, plan_file, targets):
        measured.append(list(targets))
        return {"status": "pass", "status_after": "pass", "tests_run": 3, "tests_failed": 0, "failing": []}

    monkeypatch.setattr(dispatch_test_leg, "_RUN_LEG", leg)
    reply = dispatch_test_leg._test_leg(
        {"plan_path": str((run / "manifest.json").relative_to(root)), "run_base_sha": base, "wait": True}, repo_root=root / ".git"
    )
    assert measured == [[TEST_PATH]] and reply["verdict"] == "APPROVED"
    assert json.loads((run / "test-leg.json").read_text(encoding="utf-8"))["tests_run"] == 3


def test_a_zero_test_leg_keeps_the_typed_refusal_and_a_dirty_test_file_is_measured_as_it_stands(world, monkeypatch) -> None:
    root, run, _ = world
    base = _git(root, "rev-parse", "HEAD")
    _commit_test_file(root)
    params = {"plan_path": str((run / "manifest.json").relative_to(root)), "run_base_sha": base, "wait": True}
    monkeypatch.setattr(dispatch_test_leg, "_RUN_LEG", lambda r, p, t: {"status": "pass", "tests_run": 0})
    with pytest.raises(CallerFacingValidationError) as err:
        dispatch_test_leg._test_leg(params, repo_root=root / ".git")
    assert "the scoped test leg did not complete (the matched-head leg measured no test)" in str(err.value)
    (root / TEST_PATH).write_text("changed\n", encoding="utf-8")
    assert not (run / "test-leg.json").exists()
    ran: list = []
    green = {"status": "pass", "status_after": "pass", "tests_run": 1, "tests_failed": 0, "failing": []}
    monkeypatch.setattr(dispatch_test_leg, "_RUN_LEG", lambda r, p, t: ran.append(t) or dict(green))
    assert dispatch_test_leg._test_leg(params, repo_root=root / ".git")["verdict"] == "APPROVED"
    assert ran == [[TEST_PATH]]
    recorded = json.loads((run / "test-leg.json").read_text(encoding="utf-8"))
    assert recorded["tested_blobs"][TEST_PATH] == _git(root, "hash-object", TEST_PATH)


def test_review_prep_reports_a_test_leg_refusal_as_that_refusal_not_no_slices() -> None:
    from coordinator_core.ops.review_mint import execute_review

    golden = (Path(__file__).parent / "fixtures" / "grind-fixture.golden.mjs").read_text(encoding="utf-8")
    assert "_prepTyped ? 'review prep refused by dispatch.test_leg'" in golden and "includes('dispatch.test_leg:')" in golden
    assert execute_review.TEST_LEG_REFUSED_HALT == "review prep refused by dispatch.test_leg"
    assert not execute_review.TEST_LEG_REFUSED_HALT.startswith(execute_review.NO_SLICES_HALT)
