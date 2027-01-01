"""The test leg runs a target the run named whatever its marker, and still refuses a missing or empty target."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401
from coordinator_core.testing import git_setup

ENGINE = Path(__file__).resolve().parents[3]
SLOW_ONLY = "import pytest\n\n\n@pytest.mark.slow\ndef test_slow():\n    assert True\n"
MIXED = SLOW_ONLY + "\n\ndef test_fast():\n    assert True\n"
INI = '[pytest]\naddopts = -m "not slow"\nmarkers =\n    slow: slow\n'
GIT = ["git", "-c", "user.email=t@example.com", "-c", "user.name=t"]


@pytest.fixture(scope="module")
def fixture_repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("marked_target") / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text(INI, encoding="utf-8")
    (root / "tests" / "test_slow.py").write_text(SLOW_ONLY, encoding="utf-8")
    (root / "tests" / "test_mixed.py").write_text(MIXED, encoding="utf-8")
    (root / "tests" / "test_empty.py").write_text("VALUE = 1\n", encoding="utf-8")
    init_repo_from_template(root)
    git_setup.run(["git", "add", "pytest.ini", "tests"], cwd=root, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run([*GIT, "commit", "-qm", "init"], cwd=root, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return root


def _leg(repo: Path, outside: Path, *args: str, target: str) -> dict:
    out = outside / f"{target.replace('/', '_')}-{len(args)}.json"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(ENGINE), os.environ.get("PYTHONPATH", "")]))}
    subprocess.run([sys.executable, "-m", "coordinator_core.ops.test_leg_run", "--repo-root", str(repo),
                    "--out", str(out), *args, "--", target], cwd=outside, env=env, capture_output=True, check=False,
                   timeout=300, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(out.read_text(encoding="utf-8"))


def _seen(doc: dict) -> tuple:
    return doc["status"], doc["tests_run"], doc.get("zero_run_cause")


@pytest.mark.parametrize("touch", [False, True], ids=["plain", "touched"])
def test_a_declared_file_whose_only_test_is_slow_runs_under_a_config_that_deselects_slow(fixture_repo, tmp_path, touch):
    target = "tests/test_slow.py"
    args = ("--touched", target, "--base-sha", "HEAD") if touch else ()
    assert _seen(_leg(fixture_repo, tmp_path, *args, target=target)) == ("pass", 1, None)


@pytest.mark.parametrize("touch", [False, True], ids=["plain", "touched"])
def test_a_slow_test_beside_a_fast_one_both_run(fixture_repo, tmp_path, touch):
    target = "tests/test_mixed.py"
    args = ("--touched", target, "--base-sha", "HEAD") if touch else ()
    assert _seen(_leg(fixture_repo, tmp_path, *args, target=target)) == ("pass", 2, None)


def test_a_node_id_of_a_slow_test_runs(fixture_repo, tmp_path):
    doc = _leg(fixture_repo, tmp_path, target="tests/test_mixed.py::test_slow")
    assert _seen(doc) == ("pass", 1, None)


@pytest.mark.parametrize("touch", [False, True], ids=["plain", "touched"])
def test_a_missing_target_and_a_file_with_no_tests_are_still_refused(fixture_repo, tmp_path, touch):
    for target, cause in (("tests/test_absent.py", "missing-target"), ("tests/test_empty.py", "empty-selection")):
        args = ("--touched", target, "--base-sha", "HEAD") if touch else ()
        status, run, seen = _seen(_leg(fixture_repo, tmp_path, *args, target=target))
        assert (status, run, seen) == ("error", 0, cause)
