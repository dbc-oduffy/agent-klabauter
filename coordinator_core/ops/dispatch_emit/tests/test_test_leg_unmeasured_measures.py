"""The dispatch.test_leg unmeasured path measures the scoped tests now through the repo's test-leg
runner, or refuses with a typed error naming the remediable action -- never a findings-only sidecar
whose note is ``diff tests unmeasured``."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import dispatch_test_leg as leg

PLAN_ID = "pln-test-leg-measures-000001"
SHA = "a" * 40
MEASURED = {
    "status": "pass", "status_after": "pass", "tests_run": 3, "tests_failed": 0,
    "failing": [], "failing_detail": [], "pre_existing": [], "reverted": [],
}
REVIEW_KEYS = {"sidecar_path", "agent_type", "verdict", "findings", "rebuild_recommended", "em_may_think_differently"}

_PLAN = """---
plan_id: %s
---

# plan

## Tasks

```yaml plan-tasks
- id: C1
  writes:
  - coordinator_core/ops/widget.py
  - coordinator_core/ops/tests/test_widget.py
```
""" % PLAN_ID

_PLAN_NO_TESTS = """---
plan_id: %s
---

# plan

## Tasks

```yaml plan-tasks
- id: C1
  writes:
  - coordinator_core/ops/widget.py
```
""" % PLAN_ID


def _repo(tmp_path: Path, plan_body: str = _PLAN) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "plan.md").write_text(plan_body, encoding="utf-8")
    return root


def _unmeasured(monkeypatch: pytest.MonkeyPatch, measured=None, failure=None) -> list:
    """No fresh record, a fixed run base, and a captured measurement seam: `measured` is the verdict
    the seam answers, `failure` the exception it raises; returns the `(root, targets)` calls."""
    monkeypatch.setattr(leg, "_committed_at", lambda root, sha: datetime(2020, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(leg, "latest_tests_record", lambda *a, **k: None)
    calls: list = []

    def seam(root: Path, targets: list) -> dict:
        calls.append((root, list(targets)))
        if failure is not None:
            raise failure
        return measured

    monkeypatch.setattr(leg, "_run_scoped_tests", seam)
    return calls


def test_absent_record_measures_now_and_returns_the_result_json(tmp_path, monkeypatch):
    calls = _unmeasured(monkeypatch, measured=dict(MEASURED))
    out = leg._test_leg({"plan_path": "plan.md", "run_base_sha": SHA}, repo_root=_repo(tmp_path))
    assert out["status"] == "pass" and out["tests_run"] == 3
    assert "sidecar_path" not in out and "verdict" not in out
    assert calls and calls[0][1] == ["coordinator_core/ops/tests/test_widget.py"]


def test_the_measurement_targets_come_from_the_plans_test_surface(tmp_path, monkeypatch):
    calls = _unmeasured(monkeypatch, measured=dict(MEASURED))
    root = _repo(tmp_path)
    leg._test_leg({"plan_path": "plan.md", "run_base_sha": SHA, "repo_root": str(root)})
    assert calls[0][0] == root and calls[0][1] == ["coordinator_core/ops/tests/test_widget.py"]


def test_no_test_surface_refuses_naming_the_action(tmp_path, monkeypatch):
    calls = _unmeasured(monkeypatch, measured=dict(MEASURED))
    root = _repo(tmp_path, plan_body=_PLAN_NO_TESTS)
    with pytest.raises(CallerFacingValidationError) as exc:
        leg._test_leg({"plan_path": "plan.md", "run_base_sha": SHA}, repo_root=root)
    message = str(exc.value)
    assert "no recorded test verdict newer than the run base" in message
    assert "tests-reverify" in message
    assert not calls


def test_measurement_failure_refuses_naming_the_command_to_run(tmp_path, monkeypatch):
    _unmeasured(monkeypatch, failure=OSError("spawn failed"))
    root = _repo(tmp_path)
    with pytest.raises(CallerFacingValidationError) as exc:
        leg._test_leg({"plan_path": "plan.md", "run_base_sha": SHA}, repo_root=root)
    message = str(exc.value)
    assert "coordinator_core.ops.test_leg_run" in message
    assert "coordinator_core/ops/tests/test_widget.py" in message
    assert "tests-reverify" in message


def test_a_fresh_record_still_returns_the_whole_diff_review_result(tmp_path, monkeypatch):
    monkeypatch.setattr(leg, "_committed_at", lambda root, sha: datetime(2020, 1, 1, tzinfo=timezone.utc))
    record = {"tests": {"status": "pass", "run": 7, "failed": 0},
              "record_path": "state/delivery-verdicts/2026-12/x.tests.1.md"}
    monkeypatch.setattr(leg, "latest_tests_record", lambda *a, **k: dict(record))
    # a fresh record never measures: the seam, if hit, fails the test
    monkeypatch.setattr(leg, "_run_scoped_tests", lambda *a, **k: pytest.fail("fresh record must not measure"))
    root = _repo(tmp_path)
    out = leg._test_leg({"plan_path": "plan.md", "run_base_sha": SHA}, repo_root=root)
    assert set(out) == REVIEW_KEYS
    assert (out["verdict"], out["findings"], out["agent_type"]) == ("APPROVED", 0, "dispatch.test_leg")
