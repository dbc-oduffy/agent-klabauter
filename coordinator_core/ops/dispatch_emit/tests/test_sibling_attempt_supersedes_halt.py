"""A clean sibling fire of a run whose products landed supersedes a failed driver fire's halt."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import fire

RUN = "warp-2026-12-04-sibling-attempt-supersedes-halt-20261204T010000-153365"


@pytest.fixture(autouse=True)
def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    monkeypatch.setattr(halted_run, "find_split_trees", lambda *_a, **_k: [])
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: tmp_path / "fires")
    (tmp_path / "fires").mkdir()


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _repo(root: Path, trailer: bool) -> None:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "f.txt").write_text("x", encoding="utf-8")
    _git(root, "add", "f.txt")
    msg = f"land the run\n\nRun-Id: {RUN}\n" if trailer else "unrelated\n"
    _git(root, "commit", "-q", "-m", msg)


def _run_dir(root: Path, stage: str = "minted") -> Path:
    rd = record_dir(root, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": stage, "last_activity_at": "2020-01-01T00:00:00Z"}), encoding="utf-8")
    return rd


def _fire(root: Path, fire_id: str, outcome: str) -> dict:
    record = {"fire_id": fire_id, "state": "exited", "outcome": outcome, "run_id": RUN, "repo_root": str(root),
              "log_path": str(root / f"{fire_id}.log"), "outcome_basis": "stopped at run-stage 'minted'"}
    (root / "fires" / f"{fire_id}.json").write_text(json.dumps(record), encoding="utf-8")
    return record


def test_clean_sibling_with_landed_trailer_commit_skips_the_halt(tmp_path: Path) -> None:
    _repo(tmp_path, trailer=True)
    _run_dir(tmp_path)
    _fire(tmp_path, "d66d65e7a729", "clean")
    failed = _fire(tmp_path, "5a4c3e808ebc", "not_landed")
    stamp = failed_fire_halt.halt_unlanded_fire(failed)
    assert stamp["skipped"] == "superseded by fire d66d65e7a729" and stamp["runs"] == []
    assert halted_run._read(record_dir(tmp_path, RUN)) is None


def test_clean_sibling_with_landed_run_stage_skips_the_halt(tmp_path: Path) -> None:
    _repo(tmp_path, trailer=False)
    _run_dir(tmp_path, "landed")
    _fire(tmp_path, "d66d65e7a729", "clean")
    stamp = failed_fire_halt.halt_unlanded_fire(_fire(tmp_path, "5a4c3e808ebc", "not_landed"))
    assert stamp["skipped"].startswith("superseded by fire ")


def test_preexisting_run_failed_halt_is_rewritten_superseded(tmp_path: Path) -> None:
    _repo(tmp_path, trailer=True)
    rd = _run_dir(tmp_path)
    halted_run.write_halt_marker(rd, halted=failed_fire_halt.HALT_RUN_FAILED, sizing_rel=None, reason="fire failed: x")
    _fire(tmp_path, "d66d65e7a729", "clean")
    stamp = failed_fire_halt.halt_unlanded_fire(_fire(tmp_path, "5a4c3e808ebc", "not_landed"))
    assert stamp["skipped"] == "superseded by fire d66d65e7a729"
    marker = halted_run._read(rd)
    assert marker["status"] == halted_run.STATUS_SUPERSEDED
    assert marker[halted_run.SUPERSEDED_EVIDENCE_FIELD]["fire_id"] == "d66d65e7a729"


def test_preexisting_non_run_failed_halt_is_left_alone(tmp_path: Path) -> None:
    _repo(tmp_path, trailer=True)
    rd = _run_dir(tmp_path)
    halted_run.write_halt_marker(rd, halted="parked", sizing_rel=None, reason="parked earlier")
    _fire(tmp_path, "d66d65e7a729", "clean")
    stamp = failed_fire_halt.halt_unlanded_fire(_fire(tmp_path, "5a4c3e808ebc", "not_landed"))
    assert stamp["skipped"] == "marker already halted"
    assert halted_run._read(rd)["status"] == halted_run.STATUS_HALTED


def test_clean_sibling_without_landed_products_does_not_supersede(tmp_path: Path) -> None:
    _repo(tmp_path, trailer=False)
    _run_dir(tmp_path)
    _fire(tmp_path, "d66d65e7a729", "clean")
    stamp = failed_fire_halt.halt_unlanded_fire(_fire(tmp_path, "5a4c3e808ebc", "not_landed"))
    assert stamp["runs"] == [RUN] and halted_run._read(record_dir(tmp_path, RUN))["status"] == halted_run.STATUS_HALTED


def test_failed_sibling_with_landed_products_does_not_supersede(tmp_path: Path) -> None:
    _repo(tmp_path, trailer=True)
    _run_dir(tmp_path)
    _fire(tmp_path, "d66d65e7a729", "failed")
    stamp = failed_fire_halt.halt_unlanded_fire(_fire(tmp_path, "5a4c3e808ebc", "not_landed"))
    assert stamp["runs"] == [RUN]


def test_commit_backoff_is_free_then_doubles_then_caps() -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt as ffh

    assert ffh.commit_backoff_secs(ffh.COMMIT_FREE_ATTEMPTS) == 0.0
    assert ffh.commit_backoff_secs(ffh.COMMIT_FREE_ATTEMPTS + 1) == ffh.COMMIT_BACKOFF_BASE_SECS
    assert ffh.commit_backoff_secs(ffh.COMMIT_FREE_ATTEMPTS + 2) == 2 * ffh.COMMIT_BACKOFF_BASE_SECS
    assert ffh.commit_backoff_secs(50) == ffh.COMMIT_BACKOFF_MAX_SECS == 900.0
