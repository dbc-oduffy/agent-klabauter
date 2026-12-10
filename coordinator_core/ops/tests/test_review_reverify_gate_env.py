"""review.reverify's foreign-only leg and the baseline measure run pytest under the repo's declared gate env."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops import reverify_base_measure as rbm
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import repo_gate_env

NODE = "tests/test_pinned.py::test_sees_pin"
TEST_FILE = "tests/test_pinned.py"
GOOD_SCRIPT = (
    "import json, pathlib\n"
    "print(json.dumps({'pythonpath_prepend': [str(pathlib.Path(__file__).parent / 'pin')], 'env': {}}))\n")


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _repo(tmp_path: Path, *, declare: bool, script: str = GOOD_SCRIPT) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "pin" / "pinned_marker").mkdir(parents=True)
    (repo / "pin" / "pinned_marker" / "__init__.py").write_text("VALUE = 'pinned'\n", encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / ".gitignore").write_text("coordinator.local.md\n", encoding="utf-8")
    (repo / "coordinator.local.md").write_text(
        f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n', encoding="utf-8")
    (repo / TEST_FILE).write_text(
        "def test_sees_pin():\n    import pinned_marker\n    assert pinned_marker.VALUE == 'pinned'\n",
        encoding="utf-8")
    if declare:
        (repo / "pyproject.toml").write_text('[tool.coordinator.test_leg]\ngate_env = "gate_env.py"\n', encoding="utf-8")
        (repo / "gate_env.py").write_text(script, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return repo, _git(repo, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    repo_gate_env.clear_cache()
    yield
    repo_gate_env.clear_cache()


def _foreign_red(repo: Path) -> set:
    return rr._red_at_foreign_only(repo, {NODE: TEST_FILE}, {TEST_FILE: (repo / TEST_FILE).read_bytes()})


def test_foreign_only_leg_imports_the_pinned_module_under_a_declared_gate_env(tmp_path):
    repo, _ = _repo(tmp_path, declare=True)
    assert _foreign_red(repo) == set()


def test_foreign_only_leg_without_the_key_fails_the_pinned_import(tmp_path):
    repo, _ = _repo(tmp_path, declare=False)
    assert _foreign_red(repo) == {NODE}


def test_a_failing_gate_script_classes_nothing_and_runs_no_export(tmp_path, monkeypatch):
    repo, _ = _repo(tmp_path, declare=True, script="import sys\nsys.exit(4)\n")
    real, spawned = cov._run, []

    def spy(argv, *a, **k):
        spawned.append(list(argv))
        return real(argv, *a, **k)

    monkeypatch.setattr(cov, "_run", spy)
    assert _foreign_red(repo) == set()
    assert not [a for a in spawned if "pytest" in a]


def test_pytest_env_without_root_is_unchanged_and_with_root_carries_the_pin(tmp_path):
    repo, _ = _repo(tmp_path, declare=True)
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    bare = cov._pytest_env(tmp, repo, [TEST_FILE])
    gated = cov._pytest_env(tmp, repo, [TEST_FILE], root=repo)
    assert str(repo / "pin") not in bare.get("PYTHONPATH", "")
    assert gated["PYTHONPATH"].split(":" if sys.platform != "win32" else ";")[0] == str(repo / "pin")


def test_base_measure_runs_the_baseline_under_a_declared_gate_env(tmp_path):
    repo, sha = _repo(tmp_path, declare=True)
    red, green, err = rbm.measure_ids(sha, [NODE], str(repo))
    assert (err, red, green) == (None, set(), {NODE})


def test_base_measure_without_the_key_measures_the_pinned_import_red(tmp_path):
    repo, sha = _repo(tmp_path, declare=False)
    red, green, err = rbm.measure_ids(sha, [NODE], str(repo))
    assert (err, red, green) == (None, {NODE}, set())


def test_a_failing_gate_script_leaves_the_base_measures_unmeasured_not_raising(tmp_path, monkeypatch):
    repo, sha = _repo(tmp_path, declare=True, script="import sys\nsys.exit(4)\n")
    monkeypatch.setattr(cov, "_advance", lambda *a, **k: 0)
    monkeypatch.setattr(cov, "_mirror_closure", lambda mroot: None)
    monkeypatch.setattr(cov, "_pytest_argv", lambda *a, **k: ["pytest"])
    dest, mroot = tmp_path / "dest", tmp_path / "mroot"
    assert cov._collection_failing_at_base(dest, mroot, repo, "run-1", sha, [TEST_FILE], None) == frozenset()
    assert cov._base_failing_body(dest, mroot, repo, "run-2", sha, [NODE], None) == frozenset()


def test_base_measure_reports_failed_when_the_gate_script_fails(tmp_path):
    repo, sha = _repo(tmp_path, declare=True, script="import sys\nsys.exit(4)\n")
    assert rbm._run(sha, [NODE], str(repo))[:2] == ("failed", None)
