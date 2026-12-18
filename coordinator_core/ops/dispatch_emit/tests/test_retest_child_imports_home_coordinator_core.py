"""A retest child run from a subproject dir of the home repo imports the home repo's coordinator_core, not the engine's."""
from __future__ import annotations

import sys
from pathlib import Path

from coordinator_core.ops.dispatch_emit import retest_targeted


def _package(root: Path) -> Path:
    pkg = root / "coordinator_core"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    return pkg


def test_a_child_in_a_subproject_cwd_imports_the_home_repos_package_over_the_engine_pythonpath(tmp_path, monkeypatch):
    home, decoy = tmp_path / "home", tmp_path / "engine"
    sub = _package(home)
    _package(decoy)
    monkeypatch.setenv("PYTHONPATH", str(decoy))
    log = tmp_path / "child.log"
    probe = "import coordinator_core, os; print(os.path.realpath(coordinator_core.__file__))"
    rc = retest_targeted._run_argv([sys.executable, "-c", probe], sub, log=log, timeout=60)
    assert rc == 0, log.read_text()
    assert log.read_text().strip() == str((sub / "__init__.py").resolve())
