"""A run with no measured-rev.json at landing is judged from its own test-leg.json, never refused for the absent record."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import landing_integrity as li
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_ID = "run-no-measured-rev"
ENOENT_SUMMARY = f"[Errno 2] No such file or directory: '{RUN_ID}/measured-rev.json'"
ZERO_CARRIED = {"targeted_tests": {"status": "error", "tests_run": 0, "tests_failed": 0, "summary": ENOENT_SUMMARY}}


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@example.invalid"), ("config", "user.name", "t")):
        git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return root


def _leg(root: Path, **fields) -> None:
    path = measured_rev_record_path(root, RUN_ID).parent / li.TEST_LEG_RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields), encoding="utf-8")


def _refused(findings, check) -> bool:
    return check == "failed" and bool(findings) and findings[0].reason == li.TARGETED_TESTS_FAILED


@pytest.mark.parametrize("params", [{}, ZERO_CARRIED, {"targeted_tests": {"status": "pass", "tests_run": 0}}])
def test_green_leg_with_no_measured_rev_does_not_refuse(repo, params):
    _leg(repo, status="pass", status_after="pass", tests_run=356, tests_failed=0, failing=[])
    assert not measured_rev_record_path(repo, RUN_ID).exists()
    findings, check = li.landing_test_gate(repo, params, RUN_ID)
    assert not findings and check != "failed"


def test_green_leg_with_no_measured_rev_drives_the_default_landing_gate(repo):
    _leg(repo, status="pass", status_after="pass", tests_run=356, tests_failed=0, failing=[])
    findings, check = li.landing_test_gate(repo, {}, RUN_ID, landed_paths=None, collect_unrun=False)
    assert li._measured_record(repo, RUN_ID) is None
    assert not findings and check != "failed"


@pytest.mark.parametrize("leg", [
    {"status": "error", "tests_run": 0, "tests_failed": 0, "summary": ENOENT_SUMMARY},
    {"status": "pass", "tests_run": 0},
])
def test_zero_test_leg_with_no_measured_rev_still_refuses(repo, leg):
    _leg(repo, **leg)
    findings, check = li.landing_test_gate(repo, ZERO_CARRIED, RUN_ID)
    assert _refused(findings, check)


def test_failed_leg_with_no_measured_rev_still_refuses(repo):
    _leg(repo, status="fail", status_after="fail", tests_run=356, tests_failed=1,
         failing=["tests/test_x.py::test_red"])
    findings, check = li.landing_test_gate(repo, {"targeted_tests": {"status": "fail", "tests_failed": 1}}, RUN_ID)
    assert findings and check not in ("pass", "pass-on-retest")


def test_no_leg_record_and_no_measured_rev_refuses_a_zero_verdict(repo):
    findings, check = li.landing_test_gate(repo, ZERO_CARRIED, RUN_ID)
    assert _refused(findings, check)
