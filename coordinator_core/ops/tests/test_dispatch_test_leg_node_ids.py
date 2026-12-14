"""dispatch.test_leg hands a plan's exact pytest node IDs to test_leg_run after `--`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from coordinator_core.ops import dispatch_test_leg

TEST = "pkg/tests/test_thing.py"
OTHER = "pkg/tests/test_other.py"


def _plan(surface: str) -> str:
    return (
        "---\nplan_id: pln-n\n---\n# P\n\n## Test surface\n\n" + surface + "\n\n"
        "```yaml plan-tasks\n- id: C1\n  title: t\n  writes:\n"
        f"  - pkg/thing.py\n  - {TEST}\n  - {OTHER}\n```\n"
    )


def _targets(tmp_path: Path, surface: str) -> list[str]:
    plan = tmp_path / "plan.md"
    plan.write_text(_plan(surface), encoding="utf-8")
    return dispatch_test_leg._plan_test_targets(plan, tmp_path)


def test_a_plan_naming_node_ids_yields_those_node_ids(tmp_path: Path) -> None:
    got = _targets(tmp_path, f"`python -m pytest {TEST}::test_x {TEST}::test_y`")
    assert got == [f"{TEST}::test_x", f"{TEST}::test_y", OTHER]


def test_a_plan_naming_only_files_still_yields_whole_files(tmp_path: Path) -> None:
    assert _targets(tmp_path, f"`python -m pytest {TEST} {OTHER}`") == [TEST, OTHER]
    assert _targets(tmp_path, "No test command named.") == [TEST, OTHER]


def test_a_node_id_for_a_file_outside_the_spine_writes_is_dropped(tmp_path: Path) -> None:
    got = _targets(tmp_path, f"`python -m pytest {TEST}::test_x pkg/tests/test_unscoped.py::test_z`")
    assert got == [f"{TEST}::test_x", OTHER]


def test_the_measuring_subprocess_receives_the_node_ids_after_the_separator(tmp_path: Path, monkeypatch) -> None:
    seen: list[list[str]] = []

    def fake_run(argv, **_kw):
        seen.append(list(argv))
        out = Path(argv[argv.index("--out") + 1])
        out.write_text(json.dumps({"status": "pass"}), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(dispatch_test_leg.subprocess, "run", fake_run)
    plan = tmp_path / "plan.md"
    plan.write_text(_plan(f"`python -m pytest {TEST}::test_x`"), encoding="utf-8")
    targets = dispatch_test_leg._plan_test_targets(plan, tmp_path)
    dispatch_test_leg._subprocess_leg(tmp_path, plan, targets)
    argv = seen[0]
    assert argv[argv.index("--") + 1:] == [f"{TEST}::test_x", OTHER]
