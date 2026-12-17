"""A plan-declared test target written relative to a declared write's subproject runs from the repo root without
reading as missing; a target that exists nowhere still halts selected-test-missing."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

RUN = "run-subproject-relative"
SUB = "tools/likeness-prototype"
BARE = "tests/test_driver.py"
GIT = ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", "-c", "commit.gpgsign=false"]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(tmp_path: Path, declared: list[str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _write(repo / SUB / "pyproject.toml", "[tool.pytest.ini_options]\n")
    _write(repo / SUB / "src" / "driver.py", "VALUE = 1\n")
    _write(repo / SUB / BARE, "def test_driver():\n    assert True\n")
    subprocess.run([*GIT, "-C", str(repo), "add", "-A"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "commit", "-qm", "seed"], check=True)
    _write(repo / "state" / "warp" / RUN / "manifest.json", json.dumps({
        "declared_test_targets": declared,
        "rows": [{"id": "C1", "writes": [f"{SUB}/src/driver.py"]}],
    }))
    return repo


def _leg(repo: Path, out: Path, *targets: str) -> dict:
    tlr.main(["--repo-root", str(repo), "--run-id", RUN, "--out", str(out), "--", *targets])
    return json.loads(out.read_text(encoding="utf-8"))


def test_a_declared_subproject_relative_target_runs_with_no_missing_target(tmp_path):
    repo = _repo(tmp_path, [BARE])
    data = _leg(repo, tmp_path / "leg.json", BARE)
    assert not data.get("missing_targets")
    assert data["tests_run"] >= 1 and data["status"] == "pass"
    assert data["targets_run"] == [f"{SUB}/{BARE}"]


def test_a_declared_untracked_subproject_test_the_run_wrote_runs_with_no_missing_target(tmp_path):
    repo = _repo(tmp_path, [BARE])
    subprocess.run([*GIT, "-C", str(repo), "rm", "-q", "--cached", f"{SUB}/{BARE}"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "commit", "-qm", "untrack"], check=True)
    manifest = repo / "state" / "warp" / RUN / "manifest.json"
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    doc["rows"][0]["writes"].append(f"{SUB}/{BARE}")
    manifest.write_text(json.dumps(doc), encoding="utf-8")
    data = _leg(repo, tmp_path / "leg.json", BARE)
    assert not data.get("missing_targets")
    assert data["tests_run"] >= 1 and data["status"] == "pass"
    assert data["targets_run"] == [f"{SUB}/{BARE}"]


def test_a_declared_target_that_exists_nowhere_stays_selected_test_missing(tmp_path):
    repo = _repo(tmp_path, ["tests/test_nowhere.py"])
    data = _leg(repo, tmp_path / "leg.json", "tests/test_nowhere.py")
    assert data["tests_run"] == 0
    assert data["status_after"] == "indeterminate"
    assert data[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_SELECTED_TEST_MISSING
    assert data["missing_targets"] == ["tests/test_nowhere.py"]
