"""ask_stage emits a cumulative declared-test scope per non-last wave."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.ask_stage import stage
from pathlib import Path

PLAN_REL = "docs/plans/2026-10-01-wave-targets.md"


def _plan(rows: list[tuple[str, str, str | None]]) -> str:
    out = ["---", "deliverable_id: dlv-wave-abc123", "---", "# Wave targets", "", "## Problem", "", "x", "",
           "## Tasks", "", "```yaml plan-tasks"]
    for rid, path, dep in rows:
        out += [f"- id: {rid}", f"  title: row {rid}", "  change_kind: code-edit", f"  surface: {path}",
                "  writes:", f"    - {path}"]
        if dep:
            out += ["  depends_on:", f"    - chunk: {dep}", "      gate_kind: output-consumption-runtime"]
    out += ["```", ""]
    return "\n".join(out)


def _repo(tmp_path, rows):
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / PLAN_REL).write_text(_plan(rows), encoding="utf-8", newline="\n")
    for _, path, _ in rows:
        if path.endswith(".py"):
            tests = tmp_path / "pkg" / "tests"
            tests.mkdir(parents=True, exist_ok=True)
            (tests / f"test_{path.rsplit('/', 1)[-1]}").write_text("", encoding="utf-8")
    return tmp_path


@pytest.fixture
def three_wave(tmp_path: Path):
    return _repo(tmp_path, [("C1", "pkg/a.py", None), ("C2", "pkg/b.py", "C1"), ("C3", "pkg/c.py", "C2")])


def test_three_wave_stage_keys_every_wave_but_the_last_and_is_cumulative(three_wave) -> None:
    m = stage(three_wave, run_id="r1", plan_rel=PLAN_REL)
    assert {r.id: r.wave for r in m.rows} == {"C1": 0, "C2": 1, "C3": 2}
    assert set(m.wave_test_targets) == {"0", "1"}
    assert set(m.wave_test_targets["0"]) < set(m.wave_test_targets["1"])
    assert set(m.wave_test_targets["1"]) < set(m.test_targets)
    assert "pkg/tests/test_a.py" in m.wave_test_targets["0"]


def test_wave_without_a_testable_write_has_no_key(tmp_path: Path) -> None:
    root = _repo(tmp_path, [("C1", "docs/note.md", None), ("C2", "pkg/b.py", "C1"), ("C3", "pkg/c.py", "C2")])
    m = stage(root, run_id="r1", plan_rel=PLAN_REL)
    assert "0" not in m.wave_test_targets
    assert m.wave_test_targets["1"] == ("pkg/tests/test_b.py",)


def test_single_wave_stage_has_no_wave_targets(tmp_path: Path) -> None:
    root = _repo(tmp_path, [("C1", "pkg/a.py", None)])
    assert stage(root, run_id="r1", plan_rel=PLAN_REL).wave_test_targets == {}


def test_declared_terminal_targets_preserve_wave_scope(three_wave: Path) -> None:
    for name in ("test_contract.py", "test_message budget.py", "test_windows.py", "test_unrelated.py"):
        (three_wave / "pkg" / "tests" / name).touch()
    with (three_wave / PLAN_REL).open("a", encoding="utf-8") as plan:
        plan.write(
            "\n## Test surface\n\n"
            "Run `python -m pytest pkg/tests/test_contract.py 'pkg/tests/test_message budget.py' "
            r".\pkg\tests\test_windows.py::test_example .\pkg\tests\test_contract.py "
            "--ignore 'pkg/tests/test_unrelated.py'`. "
            "See `pkg/tests/test_unrelated.py` for background.\n"
            "\n## Exit criteria\n\n"
            "Do not run `pytest pkg/tests/test_unrelated.py` for this change.\n"
        )

    manifest = stage(three_wave, run_id="r1", plan_rel=PLAN_REL)

    assert manifest.test_targets == (
        "pkg/tests/test_contract.py",
        "pkg/tests/test_message budget.py",
        "pkg/tests/test_windows.py::test_example",
    )
    assert manifest.no_test_target is None
    assert manifest.wave_test_targets == {
        "0": ("pkg/tests/test_a.py",),
        "1": ("pkg/tests/test_a.py", "pkg/tests/test_b.py"),
    }


_POSIX_MUTEX_CMD = (
    "/opt/py/bin/python3 /repo/coordinator/bin/with-suite-mutex -- "
    "/opt/py/bin/python3 -m pytest pkg/tests/test_x.py"
)
_WIN_ROOT = "".join(["Z", ":", "\\"])
_WINDOWS_MUTEX_CMD = (
    f"{_WIN_ROOT}py\\python.exe {_WIN_ROOT}repo\\coordinator\\bin\\with-suite-mutex.cmd -- "
    f"{_WIN_ROOT}py\\python.exe -m pytest pkg/tests/test_x.py"
)


def _staged_with_sections(root: Path, sections: str):
    (root / "pkg" / "tests" / "test_x.py").write_text("", encoding="utf-8")
    plan = (root / PLAN_REL).read_text(encoding="utf-8")
    head, tasks = plan.split("## Tasks", 1)
    (root / PLAN_REL).write_text(head + sections + "\n## Tasks" + tasks, encoding="utf-8", newline="\n")
    return stage(root, run_id="r1", plan_rel=PLAN_REL)


@pytest.mark.parametrize("command", [_POSIX_MUTEX_CMD, _WINDOWS_MUTEX_CMD])
def test_exit_criteria_absolute_mutex_command_is_discovered(three_wave: Path, command: str) -> None:
    manifest = _staged_with_sections(
        three_wave, f"\n## Exit criteria — verification\n\nRun `{command}`.\n"
    )
    assert manifest.test_targets == ("pkg/tests/test_x.py",)
    assert manifest.no_test_target is None


def test_test_surface_wins_over_exit_criteria(three_wave: Path) -> None:
    (three_wave / "pkg" / "tests" / "test_y.py").write_text("", encoding="utf-8")
    manifest = _staged_with_sections(
        three_wave,
        "\n## Test surface\n\n`python3 -m pytest pkg/tests/test_y.py`\n"
        f"\n## Exit criteria — verification\n\n`{_POSIX_MUTEX_CMD}`\n",
    )
    assert manifest.test_targets == ("pkg/tests/test_y.py",)


def test_command_under_other_section_is_not_discovered(three_wave: Path) -> None:
    manifest = _staged_with_sections(
        three_wave, f"\n## Notes\n\nRun `{_POSIX_MUTEX_CMD}`.\n"
    )
    assert "pkg/tests/test_x.py" not in manifest.test_targets
