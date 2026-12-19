"""A run sizing's `test_targets:` list is the supported way for a plan-less (XS) run to declare its test targets."""

from __future__ import annotations

import yaml

from coordinator_core.ops.dispatch_emit.ask_stage import _declared_pytest_targets, stage
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_wave_test_targets import PLAN_REL, _repo

SIZING_REL = "state/sizings/2026-12-19-fixture.yaml"
VITEST = "control/server/src/headless/cli-severity.test.ts"


def _sizing(repo, **extra):
    doc = {
        "intent": "Fix the thing",
        "exit_criterion": {"statement": "it works"},
        "estimate": {"tshirt": "XS"},
        **extra,
    }
    (repo / "state" / "sizings").mkdir(parents=True, exist_ok=True)
    (repo / SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")


def test_xs_stage_takes_the_sizing_test_targets(tmp_path):
    _sizing(tmp_path, test_targets=["pkg/tests/test_a.py::test_x", VITEST])
    write_run_scripts(tmp_path, "r1")
    m = stage(tmp_path, run_id="r1", sizing_rel=SIZING_REL, writes=["pkg/a.py"])
    assert m.test_targets[:2] == ("pkg/tests/test_a.py::test_x", VITEST)
    assert m.declared_test_targets == ("pkg/tests/test_a.py::test_x", VITEST)


def test_xs_stage_without_the_field_declares_nothing(tmp_path):
    _sizing(tmp_path)
    write_run_scripts(tmp_path, "r1")
    m = stage(tmp_path, run_id="r1", sizing_rel=SIZING_REL, writes=["pkg/a.py"])
    assert m.declared_test_targets == ()


def test_a_plan_test_surface_wins_over_the_sizing_field(tmp_path):
    root = _repo(tmp_path, [("C1", "pkg/a.py", None)])
    plan_path = root / PLAN_REL
    plan_path.write_text(
        plan_path.read_text(encoding="utf-8").replace("---\n#", f"sizing_object: {SIZING_REL}\n---\n#", 1),
        encoding="utf-8", newline="\n",
    )
    with plan_path.open("a", encoding="utf-8") as plan:
        plan.write("\n## Test surface\n\n```\npython -m pytest pkg/tests/test_a.py\n```\n")
    _sizing(root, test_targets=[VITEST])
    write_run_scripts(root, "r1")
    m = stage(root, run_id="r1", plan_rel=PLAN_REL)
    assert m.declared_test_targets == ("pkg/tests/test_a.py",)
    assert VITEST not in tuple(m.test_targets)


def test_sizing_targets_are_validated_like_plan_targets(tmp_path):
    sizing = {"test_targets": [
        "pkg\\tests\\test_a.py", "pkg/tests/test_a.py", "../outside/test_o.py", "pkg/helper.py", "pkg/noext",
        "/abs/test_b.py", 7, "pkg/tests/test_a.py::bad\tnode", "web/a.spec.ts",
    ]}
    assert _declared_pytest_targets("", tmp_path, sizing=sizing) == ("pkg/tests/test_a.py", "web/a.spec.ts")


def test_a_malformed_sizing_field_yields_nothing(tmp_path):
    assert _declared_pytest_targets("", tmp_path, sizing={"test_targets": "pkg/tests/test_a.py"}) == ()
    assert _declared_pytest_targets("", tmp_path, sizing=None) == ()


def test_a_sizing_vitest_target_meets_the_declared_runner_or_the_typed_refusal(tmp_path):
    from coordinator_core.ops import js_test_runner as jtr

    targets = _declared_pytest_targets("", tmp_path, sizing={"test_targets": [VITEST]})
    assert targets == (VITEST,) and jtr.is_js_target(targets[0])
    assert jtr.resolve_declared_runner(tmp_path) == {"undeclared": jtr.MISSING_DECLARATION}
    assert jtr.ZERO_RUN_UNDECLARED == "test-runner-undeclared"
    (tmp_path / "package.json").write_text('{"scripts": {"test": "vitest run"}}', encoding="utf-8")
    runner = jtr.resolve_declared_runner(tmp_path)
    assert runner["kind"] == "vitest" and "undeclared" not in runner
