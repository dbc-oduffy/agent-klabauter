"""E2E: `test_leg_run.main --measured --run-id` over a temp repo whose run commit removes a derived and a
plan-declared test: the derived one is pruned and recorded, the declared one is `selected-test-missing`
(indeterminate), a selection reduced to nothing is indeterminate, and every record carries the measured head."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "run-selection-e2e"
A = "tests/test_derived_a.py"
B = "tests/test_declared_b.py"
C = "tests/test_present_c.py"
PASSING = "def test_ok():\n    assert True\n"


@pytest.fixture(autouse=True)
def _drop_mirror_pool(tmp_path: Path):
    """invariant: the measured leg mirrors the temp repo into the persistent mirror pool, outside tmp_path."""
    yield
    for slot in range(cov.MIRROR_SLOTS):
        shutil.rmtree(cov.mirror_root(tmp_path, slot), ignore_errors=True)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _machine_a_repo(root: Path, declared: list[str]) -> str:
    """Base commit holds A, B and C; the run commit removes A and B. Returns the run (measured) sha, with the
    run's measured-rev record and manifest written under the record dir."""
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    (root / "tests").mkdir()
    for rel in (A, B, C):
        (root / rel).write_text(PASSING)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / A).unlink()
    (root / B).unlink()
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "run removes A and B")
    sha = _git(root, "rev-parse", "HEAD")
    record_dir = root / "state" / "warp" / RUN
    record_dir.mkdir(parents=True)
    (record_dir / "measured-rev.json").write_text(json.dumps(
        {"sha": sha, "base_sha": base, "paths": [], "removed": [A, B]}))
    (record_dir / "manifest.json").write_text(json.dumps(
        {"run_id": RUN, "test_targets": [A, B, C], "declared_test_targets": declared}))
    return sha


def _leg(root: Path, out: Path, *targets: str) -> dict:
    code = test_leg_run.main(["--repo-root", str(root), "--measured", "--run-id", RUN, "--out", str(out),
                              "--", *targets])
    assert code == test_leg_run.EXIT_OK
    return json.loads(out.read_text(encoding="utf-8"))


def _paths(record: dict, key: str) -> list[str]:
    return [entry["path"] if isinstance(entry, dict) else entry for entry in record.get(key, [])]


def test_derived_removed_test_is_pruned_and_recorded(tmp_path: Path) -> None:
    sha = _machine_a_repo(tmp_path, declared=[])
    record = _leg(tmp_path, tmp_path / "out" / "leg.json", A, C)
    assert _paths(record, "pruned_targets") == [A]
    assert record["status_after"] == "pass"
    assert record["tests_run"] >= 1
    assert record["head_sha"] == sha
    assert record["measured_at"]


def test_declared_removed_test_is_selected_test_missing_indeterminate(tmp_path: Path) -> None:
    sha = _machine_a_repo(tmp_path, declared=[B])
    record = _leg(tmp_path, tmp_path / "out" / "leg.json", A, B, C)
    assert _paths(record, "pruned_targets") == [A]
    assert record["status_after"] == "indeterminate"
    assert record["zero_run_cause"] == "selected-test-missing"
    assert f"selected-test-missing: {B}" in record["summary"]
    assert any(d["message"] == f"selected-test-missing: {B}" for d in record["failing_detail"])
    assert record["status_after"] != "pass"
    assert record["head_sha"] == sha


def test_selection_reduced_to_nothing_is_indeterminate_never_pass(tmp_path: Path) -> None:
    sha = _machine_a_repo(tmp_path, declared=[])
    record = _leg(tmp_path, tmp_path / "out" / "leg.json", A, B)
    assert set(_paths(record, "pruned_targets")) == {A, B}
    assert record["status_after"] == "indeterminate"
    assert record["zero_run_cause"] == "selected-test-missing"
    assert record.get("tests_run", 0) == 0
    assert f"selected-test-missing: {A}" in record["summary"]
    assert record["head_sha"] == sha
    assert record["measured_at"]


def test_measured_record_error_stamps_time_but_no_head(tmp_path: Path) -> None:
    _machine_a_repo(tmp_path, declared=[])
    (tmp_path / "state" / "warp" / RUN / "measured-rev.json").unlink()
    out = tmp_path / "out" / "leg.json"
    code = test_leg_run.main(["--repo-root", str(tmp_path), "--measured", "--run-id", RUN, "--out", str(out),
                              "--", C])
    record = json.loads(out.read_text(encoding="utf-8"))
    assert code != test_leg_run.EXIT_OK
    assert record["status"] == "error"
    assert record["measured_at"]
    assert record["head_sha"] is None
