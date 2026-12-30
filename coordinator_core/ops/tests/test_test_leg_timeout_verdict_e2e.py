"""E2E: a test leg killed at its deadline records a timeout verdict that the landing gate reads as unfinished, not failed."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.testing import git_setup

REPO = Path(__file__).resolve().parents[3]
TARGET = "tests/test_slow.py"
# The stub passes one test at once, then sleeps far past the budget: the deadline lands mid-run on any box.
BUDGET_S = 20
_STUB = "import time\n\n\ndef test_fast():\n    assert True\n\n\ndef test_sleeps_past_budget():\n    time.sleep(300)\n"


@pytest.fixture(scope="module")
def leg_verdict(tmp_path_factory) -> dict:
    root = tmp_path_factory.mktemp("stubrepo")
    (root / "tests").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(
        f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n', encoding="utf-8")
    (root / TARGET).write_text(_STUB, encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run([*git, "init", "-q"], check=True, creationflags=flags)
    git_setup.run([*git, "add", "-A"], check=True, creationflags=flags)
    git_setup.run([*git, "commit", "-q", "-m", "stub"], check=True, creationflags=flags)
    out = root / "leg.json"
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.test_leg_run", "--repo-root", str(root),
         "--run-id", "timeout-verdict-e2e", "--budget-s", str(BUDGET_S), "--out", str(out), "--", TARGET],
        cwd=str(root), env=env, capture_output=True, text=True, timeout=BUDGET_S + 120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.read_text(encoding="utf-8"))


def test_deadline_killed_leg_records_timeout_and_gate_reads_timed_out(leg_verdict):
    verdict = leg_verdict
    timeout = verdict.get("timeout")
    assert isinstance(timeout, dict), f"no timeout block (zero-collected path?): {verdict.get('summary')}"
    assert timeout["cause"] == "deadline"
    assert timeout["tests_completed"] > 0
    assert verdict["tests_failed"] == 0
    assert not verdict.get("failed_tests")

    findings, check = ltt.failed_targeted_tests(verdict)
    assert check == "failed"
    reasons = [f.reason for f in findings]
    assert reasons == [ltt.LEG_TIMED_OUT]
    assert ltt.ZERO_FAIL_UNATTRIBUTED not in reasons


@pytest.fixture(scope="module")
def hung_verdict(tmp_path_factory) -> dict:
    """A leg whose one test sleeps past a 3s per-test timeout, well inside the leg budget."""
    root = tmp_path_factory.mktemp("hungrepo")
    (root / "tests").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(
        f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n', encoding="utf-8")
    (root / TARGET).write_text(_STUB, encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run([*git, "init", "-q"], check=True, creationflags=flags)
    git_setup.run([*git, "add", "-A"], check=True, creationflags=flags)
    git_setup.run([*git, "commit", "-q", "-m", "stub"], check=True, creationflags=flags)
    out = root / "leg.json"
    runner = ("import sys\nimport coordinator_core.ops.test_leg_run as t\nt.PER_TEST_TIMEOUT_S = 3\n"
              "sys.exit(t.main(sys.argv[1:]))\n")
    subprocess.run(
        [sys.executable, "-c", runner, "--repo-root", str(root), "--run-id", "hung-verdict-e2e",
         "--budget-s", "120", "--out", str(out), "--", TARGET],
        cwd=str(root), env={**os.environ, "PYTHONPATH": str(REPO)}, capture_output=True, text=True,
        timeout=240, creationflags=flags,
    )
    return json.loads(out.read_text(encoding="utf-8"))


def test_per_test_timeout_names_the_hung_test_and_the_gate_reads_timed_out(hung_verdict):
    block = hung_verdict.get("timeout")
    assert isinstance(block, dict), f"no timeout block: {hung_verdict.get('summary')}"
    assert block["hung_test"] == f"{TARGET}::test_sleeps_past_budget"
    findings, check = ltt.failed_targeted_tests(hung_verdict)
    assert check == "failed"
    assert [f.reason for f in findings] == [ltt.LEG_TIMED_OUT]
    assert block["hung_test"] in findings[0].detail


def test_same_verdict_without_timeout_block_would_name_no_failure(leg_verdict):
    verdict = leg_verdict
    stripped = {k: v for k, v in verdict.items() if k != ltt.TIMEOUT_KEY}
    findings, _ = ltt.failed_targeted_tests(stripped)
    assert ltt.LEG_TIMED_OUT not in [f.reason for f in findings]
