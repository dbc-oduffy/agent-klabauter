"""A plan's `ue:<uproject>::<filter>` Test surface target rides `manifest.test_targets` and clears the EM-owed hand-off."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.ask_stage import _declared_pytest_targets, stage
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts

_PLAN_REL = "docs/plans/2026-12-19-fixture.md"
_UE_ROW = """- id: E1
  title: run the UE automation tests
  change_kind: code-edit
  performer: em
  test_criterion:
    kind: ue-automation
    tests:
      - Project.Foo.Spawns
  depends_on:
    - chunk: C1
      gate_kind: output-consumption-runtime
"""


def _plan(test_surface: str) -> str:
    return (
        "---\ndeliverable_id: dlv-fixture-abc123\n---\n# Fixture\n\n## Problem\n\nOne C++ row.\n\n"
        "## Tasks\n\n```yaml plan-tasks\n"
        "- id: C1\n  title: code\n  change_kind: code-edit\n  surface: Source/Foo.cpp\n  writes:\n"
        f"    - Source/Foo.cpp\n{_UE_ROW}```\n{test_surface}"
    )


def _staged(tmp_path, test_surface: str):
    (tmp_path / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (tmp_path / _PLAN_REL).write_text(_plan(test_surface), encoding="utf-8", newline="\n")
    write_run_scripts(tmp_path, "r1")
    return stage(tmp_path, run_id="r1", plan_rel=_PLAN_REL)


def test_a_ue_target_in_the_test_surface_stages_into_test_targets_and_clears_em_owed(tmp_path):
    surface = "\n## Test surface\n\n```\nue:P.uproject::Game.Foo\n```\n"
    m = _staged(tmp_path, surface)
    assert "ue:P.uproject::Game.Foo" in m.test_targets
    assert m.declared_test_targets == ("ue:P.uproject::Game.Foo",)
    assert m.em_owed_test_criterion is None


def test_a_plan_without_a_ue_target_keeps_the_em_owed_hand_off(tmp_path):
    m = _staged(tmp_path, "\n## Test surface\n\nNothing runnable.\n")
    assert not any(t.startswith("ue:") for t in m.test_targets)
    assert m.declared_test_targets == ()
    assert m.em_owed_test_criterion


def test_a_ue_target_is_read_from_exit_criteria_beside_a_pytest_target(tmp_path):
    plan = "## Exit criteria\n\n1. `python -m pytest pkg/tests/test_a.py` and `ue:sub/P.uproject::Game.Foo` are green.\n"
    (tmp_path / "pkg" / "tests").mkdir(parents=True)
    (tmp_path / "pkg" / "tests" / "test_a.py").write_text("", encoding="utf-8")
    assert _declared_pytest_targets(plan, tmp_path) == ("pkg/tests/test_a.py", "ue:sub/P.uproject::Game.Foo")


@pytest.mark.parametrize(
    "token",
    [
        "ue:/abs/P.uproject::Game.Foo",
        "ue:../P.uproject::Game.Foo",
        "ue:C:\\P.uproject::Game.Foo",
        "ue:P.txt::Game.Foo",
        "ue:P.uproject::",
        "ue:<uproject>::<filter>",
        "ue:P.uproject",
    ],
)
def test_an_invalid_ue_target_is_dropped(tmp_path, token):
    assert _declared_pytest_targets(f"## Test surface\n\n```\n{token}\n```\n", tmp_path) == ()


def test_a_ue_target_is_deduplicated_and_normalised(tmp_path):
    section = "## Test surface\n\n`ue:a\\P.uproject::Game.Foo` `ue:a/P.uproject::Game.Foo`\n"
    assert _declared_pytest_targets(section, tmp_path) == ("ue:a/P.uproject::Game.Foo",)
