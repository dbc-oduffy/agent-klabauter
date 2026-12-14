"""ask_stage's declared pytest targets keep a plan's exact node IDs and still validate the file part."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit.ask_stage import _declared_pytest_targets

TEST = "coordinator_core/ops/tests/test_test_leg_run.py"


def _plan(command: str) -> str:
    return f"# P\n\n## Test surface\n\n`{command}`\n"


def test_a_node_id_survives_staging_whole(tmp_path: Path) -> None:
    got = _declared_pytest_targets(_plan(f"python -m pytest {TEST}::test_x"), tmp_path)
    assert got == (f"{TEST}::test_x",)


def test_several_nodes_of_one_file_stay_distinct_and_dedupe(tmp_path: Path) -> None:
    got = _declared_pytest_targets(
        _plan(f"python -m pytest {TEST}::test_x {TEST}::TestK::test_y {TEST}::test_x"), tmp_path
    )
    assert got == (f"{TEST}::test_x", f"{TEST}::TestK::test_y")


def test_a_file_only_plan_still_stages_the_whole_file(tmp_path: Path) -> None:
    assert _declared_pytest_targets(_plan(f"python -m pytest {TEST}"), tmp_path) == (TEST,)


def test_a_backslashed_file_part_is_normalised_and_keeps_its_node(tmp_path: Path) -> None:
    got = _declared_pytest_targets(_plan("python -m pytest coordinator_core\\ops\\tests\\test_test_leg_run.py::test_x"), tmp_path)
    assert got == (f"{TEST}::test_x",)


def test_a_node_id_with_an_escaping_or_non_test_file_part_is_still_refused(tmp_path: Path) -> None:
    assert _declared_pytest_targets(_plan("python -m pytest ../outside/test_a.py::test_x"), tmp_path) == ()
    assert _declared_pytest_targets(_plan("python -m pytest coordinator_core/ops/helper.py::test_x"), tmp_path) == ()
