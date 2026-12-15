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


def test_tox_ini_registers(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "tox.ini").write_text("[pytest]\nmarkers =\n    pending_fix: p\n", encoding="utf-8")
    assert cov.tier_marker_expr(root) == "not pending_fix"


def test_config_edit_is_seen_by_the_warm_cache(tmp_path):
    import os

    root = tmp_path / "repo"
    root.mkdir()
    ini = root / "pytest.ini"
    ini.write_text("[pytest]\nmarkers =\n    cadence\n", encoding="utf-8")
    assert cov.tier_marker_expr(root) == "not cadence"
    ini.write_text("[pytest]\nmarkers =\n    cadence\n    complete\n", encoding="utf-8")
    st = ini.stat()
    os.utime(ini, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    assert cov.tier_marker_expr(root) == "not cadence and not complete"


def test_agent_klabauter_root_yields_the_four_clause_expression():
    from pathlib import Path

    root = Path(cov.__file__).resolve().parents[3]
    assert cov.tier_marker_expr(root) == FOUR


def test_tier_empty_note_names_only_the_argv_tiers():
    import subprocess

    proc = subprocess.CompletedProcess(["py", "-m", "not cadence and not complete"], 5, "1 deselected", "")
    out = cov._tier_empty_as_green(proc)
    assert out.returncode == 0 and "(cadence, complete)" in out.stdout


def test_explicit_empty_marker_keeps_the_m_pair(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    argv = cov._pytest_argv(root, tmp_path / "mirror", tmp_path / "bt", ["t/test_x.py"], "")[3:]
    assert argv[argv.index("-m") + 1] == ""
