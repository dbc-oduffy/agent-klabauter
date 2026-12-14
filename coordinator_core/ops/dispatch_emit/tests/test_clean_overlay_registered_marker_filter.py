"""The land verify's `-m` tier filter names only the tier markers the target repo registers."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

FOUR = "not cadence and not complete and not pending_fix and not designed_red"


def _argv(root, tmp_path):
    return cov._pytest_argv(root, tmp_path / "mirror", tmp_path / "bt", ["t/test_x.py"])[3:]


def test_no_root_keeps_the_four_clauses():
    assert cov.tier_marker_expr() == FOUR


def test_repo_registering_nothing_yields_empty_expr_and_no_m(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    assert cov.registered_markers(root) == frozenset()
    assert cov.tier_marker_expr(root) == ""
    assert "-m" not in _argv(root, tmp_path)


def test_pytest_ini_four_tiers_yield_the_four_clause_expression(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    cadence: slow\n    complete\n    pending_fix: x\n    designed_red(arg): y\n", encoding="utf-8")
    assert cov.tier_marker_expr(root) == FOUR
    argv = _argv(root, tmp_path)
    assert argv[argv.index("-m") + 1] == FOUR


def test_only_registered_tiers_are_named(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nmarkers = ["cadence: slow", "other: z"]\n', encoding="utf-8")
    assert cov.tier_marker_expr(root) == "not cadence"


def test_conftest_addinivalue_line_and_setup_cfg_register(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "conftest.py").write_text(
        'def pytest_configure(config):\n    config.addinivalue_line("markers", "complete: done")\n', encoding="utf-8")
    (root / "setup.cfg").write_text("[tool:pytest]\nmarkers =\n    designed_red: r\n", encoding="utf-8")
    assert cov.tier_marker_expr(root) == "not complete and not designed_red"


def test_malformed_config_contributes_nothing(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pyproject.toml").write_text("[tool.pytest\n", encoding="utf-8")
    (root / "pytest.ini").write_text("not an ini\n", encoding="utf-8")
    (root / "conftest.py").write_text("def (:\n", encoding="utf-8")
    assert cov.tier_marker_expr(root) == ""


def test_explicit_empty_marker_keeps_the_m_pair(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    argv = cov._pytest_argv(root, tmp_path / "mirror", tmp_path / "bt", ["t/test_x.py"], "")[3:]
    assert argv[argv.index("-m") + 1] == ""
