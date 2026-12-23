"""The `pytest-git` unit starts no more processes than its budget allows."""

from __future__ import annotations

import os
import shutil

import pytest

from coordinator_core.benchmarks import process_load
from coordinator_core.benchmarks import process_load_workload as workload

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
    pytest.mark.skipif(os.name != "nt", reason="job-object process counts are Windows only"),
]

PROCESS_LOAD_STOP_FOR = {"test-suite-git": "test_one_extra_git_start_turns_the_check_red"}


@pytest.fixture(scope="module")
def reading():
    with workload.units(("pytest-git",)) as units:
        out = process_load.measure_units(units)["pytest-git"]
    assert "processes" in out, f"pytest-git unmeasured: {out.get('unmeasured')}"
    return out


def _assert_within_budget(processes: int) -> None:
    verdict = process_load.judge({"pytest-git": {"processes": processes}}, process_load.load_budget())
    limit = process_load.load_budget()["windows"]["units"]["pytest-git"]
    assert verdict["verdict"] == "green", f"pytest-git: {processes} processes against a budget of {limit}"


def test_the_unit_is_within_budget(reading):
    _assert_within_budget(reading["processes"])


def test_one_extra_git_start_turns_the_check_red(reading):
    git = workload.Command((shutil.which("git"), "--version"), str(workload.REPO_ROOT), dict(os.environ))
    extra = process_load.run_unit(workload.Unit("pytest-git", (git,), needs_warm=False))
    assert extra.get("processes", 0) >= 1, extra
    with pytest.raises(AssertionError):
        _assert_within_budget(reading["processes"] + extra["processes"])
