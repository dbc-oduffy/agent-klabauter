"""A guard refusal of the test leg is an infrastructure retry without the destructive tail; the halt stays only
as the typed outcome after the retry also refuses. The composed brief never lets the runner rm its basetemp."""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit

_REFUSED = "{ status: 'error', tests_run: 0, tests_failed: 0, zero_run_cause: 'guard_refused', guard_refusal: 'rm denied' }"
_GREEN = "{ status: 'pass', tests_run: 3, tests_failed: 0 }"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node absent")


def _drive(first: str, second: str) -> dict:
    """Run the retry wrapper under node; each attempt returns the next scripted verdict and records its flag."""
    call = f"Promise.resolve((_calls.push({emit.GUARD_RETRY_VAR}), _calls.length === 1 ? {first} : {second}))"
    script = (
        "const _calls = []; const log = () => {};\n"
        f"({emit.guard_retry_call_js(call)}).then((r) => console.log(JSON.stringify({{ r, calls: _calls }})));"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=60, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(out.stdout)


@needs_node
@pytest.mark.spawns_process
def test_a_guard_refused_first_attempt_reruns_once_and_its_verdict_stands():
    got = _drive(_REFUSED, _GREEN)
    assert got["calls"] == [False, True]
    assert got["r"]["tests_run"] == 3


@needs_node
@pytest.mark.spawns_process
def test_a_second_refusal_returns_the_guard_refused_verdict_for_the_typed_halt():
    got = _drive(_REFUSED, _REFUSED)
    assert got["calls"] == [False, True]
    assert got["r"]["zero_run_cause"] == emit.GUARD_REFUSED_CAUSE and got["r"]["tests_run"] == 0


@needs_node
@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "verdict",
    [_GREEN, "{ status: 'error', tests_run: 0, zero_run_cause: 'collection_failure' }", "null"],
)
def test_any_other_verdict_is_not_retried(verdict):
    assert _drive(verdict, _GREEN)["calls"] == [False]


def test_the_plan_verify_launch_wraps_the_leg_and_the_halt_still_follows_the_verdict():
    launch = emit._verify_test_launch_js("agent('x')")
    assert emit.guard_retry_call_js("agent('x')") in launch
    assert emit.GUARD_REFUSED_HALT in emit._zero_run_halt_js()


def test_the_ask_verify_tests_leg_prompt_carries_the_retry_clause_only_under_the_retry_flag():
    call = ask_compose._verify_tests_call(
        head="h", anchor="a", run_id="run-1", repo_root="REPO", out_path="o.json", test_js="'t'",
    )
    flag = emit.GUARD_RETRY_VAR
    assert json.dumps(emit.GUARD_RETRY_CLAUSE) in call
    assert f"typeof {flag} !== 'undefined' && {flag} ? " in call


@pytest.mark.parametrize("surface", ["runner", "plan_judge"])
def test_the_test_brief_forbids_an_improvised_delete_of_the_basetemp(surface):
    text = emit._test_runner_clause("REPO") if surface == "runner" else emit.TEST_SCRATCH_CLAUSE
    assert "--basetemp" in text and "run-temp root" in text and "engine reaps it" in text
    assert "never run rm, rmdir, Remove-Item" in text
