"""A seed under a nested conftest root is verified by explicit path; one under no nested harness stays excluded."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    (tmp_path / "tests").mkdir()
    return tmp_path


def test_a_seed_under_a_nested_conftest_is_kept_and_a_bare_outside_seed_is_not(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "tools" / "proto" / "tests").mkdir(parents=True)
    (root / "tools" / "proto" / "conftest.py").write_text("", encoding="utf-8")
    (root / "tools" / "plain" / "tests").mkdir(parents=True)
    seeds = ["tools/proto/tests/test_a.py", "tools/proto/tests/test_a.py::test_x", "tools/plain/tests/test_b.py"]
    kept, excluded = cov.config_excluded_seeds(root, seeds)
    assert kept == seeds[:2]
    assert excluded == ["tools/plain/tests/test_b.py"]


def test_a_nested_conftest_does_not_lift_a_collect_ignore(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "tools" / "proto" / "tests").mkdir(parents=True)
    (root / "tools" / "proto" / "conftest.py").write_text('collect_ignore = ["tests/deferred"]\n', encoding="utf-8")
    kept, excluded = cov.config_excluded_seeds(root, ["tools/proto/tests/deferred/test_z.py", "tools/proto/tests/test_a.py"])
    assert kept == ["tools/proto/tests/test_a.py"]
    assert excluded == ["tools/proto/tests/deferred/test_z.py"]
