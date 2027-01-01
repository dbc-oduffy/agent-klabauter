"""test_leg_run --measured with no measured-rev.json: the leg records one, or tests git HEAD, and runs the tests."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import measured_rev
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

PIN = f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n'
RUN = "run-no-record"
TARGET = "tests/test_mod.py"


def _git(repo: Path, *args: str) -> str:
    out = git_setup.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                         capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return out.stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(PIN, encoding="utf-8")
    (root / TARGET).write_text("def test_value():\n    assert True\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.chdir(root)
    return root


def _declare(root: Path, paths: list[str]) -> None:
    manifest = measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": paths}), encoding="utf-8")


def _leg(root: Path, tmp_path: Path) -> tuple[int, dict]:
    out = tmp_path / "leg.json"
    code = tlr.main(["--measured", "--run-id", RUN, "--out", str(out), "--", TARGET])
    return code, json.loads(out.read_text(encoding="utf-8"))


@pytest.mark.spawns_process
def test_a_run_with_no_record_gets_one_recorded_and_its_tests_run(repo, tmp_path):
    _declare(repo, [TARGET])
    code, result = _leg(repo, tmp_path)
    record = json.loads(measured_rev_record_path(repo, RUN).read_text(encoding="utf-8"))
    assert re.fullmatch("[0-9a-f]{40}", record["sha"])
    assert code == 0 and result["status"] != "error" and result["tests_run"] >= 1
    assert result["head_sha"] == record["sha"]
    assert "measured_rev_source" not in result and "measured_rev_refused" not in result


@pytest.mark.spawns_process
def test_a_refused_measure_falls_back_to_git_head_loudly_and_runs_the_tests(repo, tmp_path, monkeypatch, capsys):
    _declare(repo, [TARGET])
    monkeypatch.setattr(measured_rev, "_handler", lambda params, root=None: {"error": "no manifest", "refused": "measured-rev"})
    head = _git(repo, "rev-parse", "HEAD")
    code, result = _leg(repo, tmp_path)
    assert code == 0 and result["status"] != "error" and result["tests_run"] >= 1
    assert result["head_sha"] == head and re.fullmatch("[0-9a-f]{40}", result["head_sha"])
    assert result["measured_rev_source"] == "git-head"
    assert result["measured_rev_refused"] == "no manifest"
    assert not measured_rev_record_path(repo, RUN).exists()
    err = capsys.readouterr().err
    assert "no manifest" in err and "git-head" in err
    assert "measured-rev.json" not in result.get("summary", "")


@pytest.mark.spawns_process
def test_an_undeclared_run_with_the_real_handler_also_falls_back_to_git_head(repo, tmp_path):
    code, result = _leg(repo, tmp_path)
    assert code == 0 and result["tests_run"] >= 1 and result["status"] != "error"
    assert result["measured_rev_source"] == "git-head" and "review_declared_paths" in result["measured_rev_refused"]


@pytest.mark.parametrize("record", ['{"sha": "not-a-sha"}', "{not json"])
def test_a_malformed_existing_record_still_errors_without_running_tests(repo, tmp_path, record):
    path = measured_rev_record_path(repo, RUN)
    path.parent.mkdir(parents=True)
    path.write_text(record, encoding="utf-8")
    code, result = _leg(repo, tmp_path)
    assert code != 0 and result["status"] == "error" and result["tests_run"] == 0
    assert "measured_rev_source" not in result


def test_a_conflicting_head_sha_override_still_errors(repo, tmp_path):
    out = tmp_path / "leg.json"
    code = tlr.main(["--measured", "--run-id", RUN, "--head-sha", "a" * 40, "--out", str(out), "--", TARGET])
    result = json.loads(out.read_text(encoding="utf-8"))
    assert code != 0 and result["status"] == "error" and result["tests_run"] == 0
