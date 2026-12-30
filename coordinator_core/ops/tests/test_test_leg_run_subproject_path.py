"""The test leg maps a bare subproject test path to its repo-relative file, runs it from the subproject's
rootdir, never guesses an ambiguous path, and classes a pytest not-found zero-test run an engine path fault."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401

BARE = "tests/test_live_cell.py"
GIT = ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", "-c", "commit.gpgsign=false"]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(tmp_path: Path, subs: tuple[str, ...] = ("naked-vs-coordinator",)) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_repo_from_template(repo)
    for sub in subs:
        _write(repo / sub / "pyproject.toml", "[tool.pytest.ini_options]\n")
        _write(repo / sub / "tests" / "test_live_cell.py", "def test_live_cell():\n    assert True\n")
    git_setup.run([*GIT, "-C", str(repo), "add", "-A"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run([*GIT, "-C", str(repo), "commit", "-qm", "seed"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return repo


def _leg(repo: Path, out: Path, *targets: str) -> dict:
    tlr.main(["--repo-root", str(repo), "--out", str(out), "--", *targets])
    return json.loads(out.read_text(encoding="utf-8"))


def test_bare_subproject_path_runs_from_the_subproject_rootdir(tmp_path):
    repo = _repo(tmp_path)
    data = _leg(repo, tmp_path / "leg.json", BARE)
    assert data["tests_run"] >= 1
    assert data["status"] == "pass"
    assert not data.get("missing_targets")
    assert data["cwd"] == str(repo / "naked-vs-coordinator")
    assert data["targets_run"] == ["naked-vs-coordinator/" + BARE]


def test_prefixed_path_is_unchanged_and_runs_from_the_subproject(tmp_path):
    repo = _repo(tmp_path)
    data = _leg(repo, tmp_path / "leg.json", "naked-vs-coordinator/" + BARE)
    assert data["tests_run"] >= 1 and data["status"] == "pass"
    assert data["targets_run"] == ["naked-vs-coordinator/" + BARE]


def test_ambiguous_bare_path_is_never_guessed(tmp_path):
    repo = _repo(tmp_path, ("alpha", "beta"))
    data = _leg(repo, tmp_path / "leg.json", BARE)
    assert data["tests_run"] == 0
    assert data["missing_targets"] == [BARE]
    assert data["ambiguous_targets"] == {BARE: ["alpha/" + BARE, "beta/" + BARE]}
    assert data[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_MISSING_TARGET


def test_a_failing_subproject_test_is_named_repo_relative(tmp_path):
    repo = _repo(tmp_path)
    _write(repo / "naked-vs-coordinator" / "tests" / "test_red.py", "def test_red():\n    assert False\n")
    git_setup.run([*GIT, "-C", str(repo), "add", "-A"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run([*GIT, "-C", str(repo), "commit", "-qm", "red"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    data = _leg(repo, tmp_path / "leg.json", "tests/test_red.py")
    assert data["tests_failed"] == 1
    assert data["failing"] == ["naked-vs-coordinator/tests/test_red.py::test_red"]


def test_map_subproject_targets_keeps_existing_and_option_targets(tmp_path):
    repo = _repo(tmp_path)
    mapped, ambiguous = tlr._map_subproject_targets(
        ["-q", "naked-vs-coordinator/" + BARE, BARE, "tests/nope.py"], repo, repo)
    assert mapped == ["-q", "naked-vs-coordinator/" + BARE, "tests/nope.py"]
    assert ambiguous == {}


def _tally(lines: list[str], rc: int) -> dict:
    result: dict = {"status_after": "fail", "failing": [], "failing_detail": []}
    tlr._tally(result, rc, lines, "")
    return result


def test_not_found_zero_test_output_is_an_engine_path_fault():
    result = _tally(["ERROR: file or directory not found: tests/test_live_cell.py", "no tests ran in 0.01s"], 4)
    assert result["tests_run"] == 0
    assert result[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_ENGINE_PATH_FAULT


def test_other_zero_test_failures_keep_their_cause():
    result = _tally(["ERROR collecting tests/test_x.py", "!!! Interrupted: 1 error during collection !!!",
                     "1 error in 0.10s"], 2)
    assert result[ltt.ZERO_RUN_CAUSE_KEY] != ltt.ZERO_RUN_ENGINE_PATH_FAULT


def test_a_not_found_line_beside_completed_tests_stays_no_fault():
    result = _tally(["ERROR: file or directory not found: x.py", "1 passed in 0.01s"], 4)
    assert result["tests_run"] == 1
    assert ltt.ZERO_RUN_CAUSE_KEY not in result
