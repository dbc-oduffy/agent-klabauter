"""A run whose record dir lives in a sub-project checkout has its declared test targets read from, and resolved
against, that sub-project when the leg is invoked at the parent checkout."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

SUB = "naked-vs-coordinator"
RUN = "run-subproject-root"
TARGET = "tests/test_live_cell.py"
GIT = ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", "-c", "commit.gpgsign=false"]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _write(repo / SUB / "pyproject.toml", "[tool.pytest.ini_options]\n")
    _write(repo / SUB / TARGET, "def test_live_cell():\n    assert True\n")
    subprocess.run([*GIT, "-C", str(repo), "add", "-A"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "commit", "-qm", "seed"], check=True)
    return repo


def _declare_in_sub(repo: Path) -> None:
    manifest = record_dir(repo / SUB, RUN) / "manifest.json"
    _write(manifest, json.dumps({"declared_test_targets": [TARGET]}))


def _leg(repo: Path, *targets: str) -> dict:
    return tlr.run(list(targets), base_sha=None, head_sha=None, base_export_out=None, budget_s=120,
                   cwd=str(repo), run_id=RUN)


def test_declared_targets_in_a_subproject_record_run_from_the_subproject(tmp_path):
    repo = _repo(tmp_path)
    _declare_in_sub(repo)
    data = _leg(repo)
    assert data["tests_run"] >= 1, data
    assert not data.get("missing_targets"), data
    assert data["targets_run"] == [f"{SUB}/{TARGET}"], data


def test_a_run_with_no_declared_targets_anywhere_still_runs_nothing(tmp_path):
    repo = _repo(tmp_path)
    data = _leg(repo)
    assert not data.get("tests_run")
    assert not data.get("targets_run")
