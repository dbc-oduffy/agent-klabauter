"""retest_targeted keeps the subproject prefix of a bare worker-evidence test path and runs it from the subproject."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import landing_integrity as li
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit import retest_targeted

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_ID = "run-abc"


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture(autouse=True)
def _ambient(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.testing import spawn_depth

    monkeypatch.delenv(spawn_depth.ENV_KEY, raising=False)
    monkeypatch.delenv(spawn_depth.COUNTED_KEY, raising=False)
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "pytest -q")


def _subrepo(tmp_path: Path, subs: tuple[str, ...] = ("naked-vs-coordinator",)) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    for sub in subs:
        (root / sub / "tests").mkdir(parents=True)
        (root / sub / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        (root / sub / "tests" / "test_live_cell.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _task_output(tmp_path: Path) -> Path:
    params = {"run_id": RUN_ID, "targeted_tests": {"status": "fail", "tests_failed": 1, "baseline": None}}
    out = tmp_path / "task.output"
    out.write_text(json.dumps({"next_action": {"params": params}}), encoding="utf-8")
    return out


def _retest(root: Path, tmp_path: Path, tests: str, run) -> tuple[int, dict]:
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", tests, "--repo-root", str(root), "--detached-child"],
        run=run,
    )
    return rc, json.loads(li.fresh_verdict_path(root, RUN_ID).read_text(encoding="utf-8"))


def test_bare_subproject_path_is_prefixed_and_runs_from_the_subproject(tmp_path: Path) -> None:
    root = _subrepo(tmp_path)
    seen = []
    rc, record = _retest(root, tmp_path, "tests/test_live_cell.py", lambda argv, cwd, **_kw: seen.append((argv, cwd)) or 0)
    sub = root / "naked-vs-coordinator"
    assert rc == 0 and record["status"] == "pass"
    assert record["tests"] == ["naked-vs-coordinator/tests/test_live_cell.py"]
    assert "dropped" not in record and record.get(ltt.ZERO_RUN_CAUSE_KEY) is None
    argv, cwd = seen[0]
    assert Path(cwd) == sub and argv[-1] == "tests/test_live_cell.py"


def test_root_level_target_still_runs_from_the_repo_root(tmp_path: Path) -> None:
    root = _subrepo(tmp_path)
    (root / "test_top.py").write_text("def test_t():\n    pass\n", encoding="utf-8")
    seen = []
    rc, record = _retest(root, tmp_path, "test_top.py", lambda argv, cwd, **_kw: seen.append((argv, cwd)) or 0)
    assert rc == 0 and record["tests"] == ["test_top.py"]
    assert Path(seen[0][1]) == root and seen[0][0][-1] == "test_top.py"


def test_ambiguous_bare_path_is_dropped_with_its_candidates_never_guessed(tmp_path: Path) -> None:
    root = _subrepo(tmp_path, ("sub-a", "sub-b"))
    rc, record = _retest(root, tmp_path, "tests/test_live_cell.py", lambda argv, cwd, **_kw: pytest.fail("must not run"))
    assert record["status"] == "no-tests"
    assert record["dropped"] == ["tests/test_live_cell.py"]
    assert "sub-a/tests/test_live_cell.py" in record["note"] and "sub-b/tests/test_live_cell.py" in record["note"]


def test_not_found_zero_test_log_is_an_engine_path_fault_not_test_infra(tmp_path: Path) -> None:
    root = _subrepo(tmp_path)
    (root / "naked-vs-coordinator" / "tests" / "test_live_cell.py").unlink()  # tracked, so resolvable, yet absent: collection fails

    def run(argv, cwd, *, log, append: bool = False, **_kw) -> int:
        with open(log, "a" if append else "w", encoding="utf-8") as fh:
            fh.write("ERROR: file or directory not found: tests/test_live_cell.py\n\nno tests ran in 0.01s\n")
        return 4

    # the tracked file is deleted from the tree, so the resolver keeps nothing and the target is dropped; hand the
    # leg an existing target whose launcher still reports pytest's not-found line
    (root / "test_top.py").write_text("def test_t():\n    pass\n", encoding="utf-8")
    rc, record = _retest(root, tmp_path, "test_top.py", run)
    assert rc == 2 and record["status"] == "error"
    assert record[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_ENGINE_PATH_FAULT


def test_a_usage_error_without_the_not_found_line_stays_test_infra(tmp_path: Path) -> None:
    root = _subrepo(tmp_path)
    (root / "test_top.py").write_text("def test_t():\n    pass\n", encoding="utf-8")

    def run(argv, cwd, *, log, append: bool = False, **_kw) -> int:
        with open(log, "a" if append else "w", encoding="utf-8") as fh:
            fh.write("ERROR: usage: pytest [options]\n")
        return 4

    rc, record = _retest(root, tmp_path, "test_top.py", run)
    assert record[ltt.ZERO_RUN_CAUSE_KEY] == "test_infra_failure"
