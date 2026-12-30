"""The unmeasured review path returns a scoped test action instead of a findings sidecar."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import dispatch_test_leg as leg

PLAN_ID = "pln-test-leg-measures-000001"
SHA = "a" * 40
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


def _record(monkeypatch: pytest.MonkeyPatch, record=None) -> None:
    monkeypatch.setattr(leg, "_committed_at", lambda root, sha: datetime(2020, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(leg, "latest_tests_record", lambda *a, **k: record)
    monkeypatch.setattr(leg, "_RUN_LEG", lambda root, plan_file, targets: {"tests_run": 0})


def test_no_test_surface_refuses_naming_the_action(tmp_path, monkeypatch):
    _record(monkeypatch)
    root = _repo(tmp_path, plan_body=_PLAN_NO_TESTS)
    with pytest.raises(CallerFacingValidationError) as exc:
        leg._test_leg({"plan_path": "plan.md", "run_base_sha": SHA}, repo_root=root)
    message = str(exc.value)
    assert "the plan names no test targets to measure" in message
    assert "tests-reverify" in message
    assert not (root / leg.SIDECAR_DIR).exists()


@pytest.mark.parametrize("record, reason", [
    (None, "the scoped test leg did not complete (the matched-head leg measured no test)"),
    ({"tests": {"status": "not_run"}}, "the scoped test leg did not complete (the matched-head leg measured no test)"),
])
def test_unmeasured_record_names_the_scoped_command(tmp_path, monkeypatch, record, reason):
    _record(monkeypatch, record)
    root = _repo(tmp_path)
    with pytest.raises(CallerFacingValidationError) as exc:
        leg._test_leg({"plan_path": "plan.md", "run_base_sha": SHA, "wait": True}, repo_root=root)
    message = str(exc.value)
    assert "coordinator_core.ops.test_leg_run" in message
    assert "coordinator_core/ops/tests/test_widget.py" in message
    assert "tests-reverify" in message
    assert reason in message
    assert not (root / leg.SIDECAR_DIR).exists()


def test_a_fresh_record_still_returns_the_whole_diff_review_result(tmp_path, monkeypatch):
    record = {"tests": {"status": "pass", "run": 7, "failed": 0},
              "record_path": "state/delivery-verdicts/2026-12/x.tests.1.md"}
    _record(monkeypatch, record)
    root = _repo(tmp_path)
    out = leg._test_leg({"plan_path": "plan.md", "run_base_sha": SHA}, repo_root=root)
    assert set(out) == REVIEW_KEYS
    assert (out["verdict"], out["findings"], out["agent_type"]) == ("APPROVED", 0, "dispatch.test_leg")
