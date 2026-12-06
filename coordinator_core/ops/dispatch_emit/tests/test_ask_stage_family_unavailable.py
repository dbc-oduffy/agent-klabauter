"""Pins that ask_stage routes a row to claude when its family is marked unavailable, and still routes it otherwise."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import family_availability
from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts

PLAN_REL = "docs/plans/2026-11-01-unavailable-fixture.md"
SIZING_REL = "state/sizings/2026-11-01-xs-unavailable.yaml"
RUNNER = "coordinator:family-stage-runner"
EXECUTOR = "coordinator:executor"

_PLAN = """---
deliverable_id: dlv-family-abc123
---
# Unavailable fixture

## Problem

Two executor rows under a sizing family.

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  change_kind: code-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
- id: C2
  title: second
  change_kind: code-edit
  surface: pkg/b.py
  writes:
    - pkg/b.py
```
"""


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    write_run_scripts(tmp_path, "r1", "x1run")
    home = tmp_path / "settings-home"
    home.mkdir()
    monkeypatch.setattr(family_availability, "settings_home", lambda: home)
    return tmp_path


def _stage(repo, family="grok"):
    (repo / PLAN_REL).write_text(_PLAN, encoding="utf-8", newline="\n")
    sizing = {"intent": "Fix", "exit_criterion": {"statement": "ok"}, "deliverable_id": "dlv-xs-abc123", "family": family}
    (repo / SIZING_REL).write_text(yaml.safe_dump(sizing), encoding="utf-8", newline="\n")
    report: dict = {}
    m = stage(repo, run_id="r1", plan_rel=PLAN_REL, commit_sizing_rel=SIZING_REL, family_report=report)
    return {r.id: r for r in m.rows}, report


def test_available_family_still_routes_to_the_runner(repo) -> None:
    rows, report = _stage(repo)
    assert rows["C1"].agent_type == RUNNER and rows["C1"].family == "grok"
    assert report["family_routes"] == {"C1": "grok", "C2": "grok"}


def test_unavailable_family_stages_claude_and_names_the_marker(repo) -> None:
    family_availability.mark_unavailable("grok", "HTTP 402")
    rows, report = _stage(repo)
    for rid in ("C1", "C2"):
        assert rows[rid].agent_type == EXECUTOR
        assert rows[rid].family == "" and rows[rid].fallback_brief_path == ""
    assert "family_routes" not in report
    notes = report["warnings"]
    assert any("'grok'" in n and family_availability.MARKER_NAME in n and "C1" in n for n in notes)
    assert not any("reached no row" in n for n in notes)


def test_marker_for_another_family_leaves_the_routing_alone(repo) -> None:
    family_availability.mark_unavailable("codex", "HTTP 402")
    rows, _ = _stage(repo)
    assert rows["C1"].agent_type == RUNNER and rows["C1"].family == "grok"


def test_expired_marker_routes_again(repo) -> None:
    family_availability.mark_unavailable("grok", "HTTP 402", now=1.0)
    rows, _ = _stage(repo)
    assert rows["C1"].agent_type == RUNNER
