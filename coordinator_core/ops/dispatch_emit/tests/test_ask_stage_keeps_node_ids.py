"""ask_stage's declared pytest targets keep a plan's exact node IDs and still validate the file part."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit.ask_stage import _declared_pytest_targets


def _plan(command: str) -> str:
    return f"# p\n\n## Test surface\n\n```\n{command}\n```\n"


def test_a_node_id_is_kept_whole(tmp_path):
    text = _plan("python -m pytest coordinator_core/ops/tests/test_a.py::test_x coordinator_core/ops/tests/test_a.py::TestK::test_y")
    assert _declared_pytest_targets(text, tmp_path) == (
        "coordinator_core/ops/tests/test_a.py::test_x",
        "coordinator_core/ops/tests/test_a.py::TestK::test_y",
    )


def test_a_file_only_target_stays_a_file_and_duplicates_collapse(tmp_path):
    text = _plan("python -m pytest coordinator_core/ops/tests/test_a.py coordinator_core/ops/tests/test_a.py\\\n  coordinator_core/ops/tests/test_b.py::test_z")
    assert _declared_pytest_targets(text, tmp_path) == (
        "coordinator_core/ops/tests/test_a.py",
        "coordinator_core/ops/tests/test_b.py::test_z",
    )


def test_a_node_id_in_a_non_test_or_escaping_file_is_still_refused(tmp_path):
    text = _plan("python -m pytest coordinator_core/ops/helper.py::test_x ../outside/test_o.py::test_y")
    assert _declared_pytest_targets(text, tmp_path) == ()


def test_a_node_id_with_a_control_character_is_refused(tmp_path):
    text = _plan("python -m pytest 'coordinator_core/ops/tests/test_a.py::test_x\tbad'")
    assert _declared_pytest_targets(text, tmp_path) == ()
