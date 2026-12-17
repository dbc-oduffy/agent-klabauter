"""dispatch.test_leg narrows a plan's test-file writes to the node IDs its Test surface names."""
from __future__ import annotations

import subprocess
import sys

from coordinator_core.ops import dispatch_test_leg as leg

_A = "coordinator_core/ops/tests/test_a.py"
_B = "coordinator_core/ops/tests/test_b.py"


def _plan(test_surface: str) -> str:
    return (
        "---\nplan_id: pln-node-ids-000001\n---\n\n# p\n\n## Test surface\n\n"
        f"```\n{test_surface}\n```\n\n"
        f"```plan-tasks\n- id: C1\n  writes:\n    - {_A}\n    - {_B}\n```\n"
    )


def test_named_node_ids_replace_their_file_and_unnamed_files_stay_whole(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(_plan(f"python -m pytest {_A}::test_x {_A}::test_y {_A}::test_x"), encoding="utf-8")
    assert leg._plan_test_targets(plan, tmp_path) == [f"{_A}::test_x", f"{_A}::test_y", _B]


def test_a_plan_with_file_only_test_surface_gives_files(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(_plan(f"python -m pytest {_A} {_B}"), encoding="utf-8")
    assert leg._plan_test_targets(plan, tmp_path) == [_A, _B]


def test_the_node_ids_reach_test_leg_run_argv(tmp_path, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text(_plan(f"python -m pytest {_A}::test_x"), encoding="utf-8")
    seen = {}

    def fake_run(argv, **_kw):
        seen["argv"] = argv
        out = argv[argv.index("--out") + 1]
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("{}")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(leg.subprocess, "run", fake_run)
    targets = leg._plan_test_targets(plan, tmp_path)
    leg._subprocess_leg(tmp_path, plan, targets)
    argv = seen["argv"]
    assert argv[argv.index("--") + 1:] == [f"{_A}::test_x", _B]
    assert argv[0] == sys.executable
