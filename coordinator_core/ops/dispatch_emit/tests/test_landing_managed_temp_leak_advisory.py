"""A run whose test-leg record names only managed-temp leaks lands with an advisory naming the leaking test and
every leftover entry; a leak beside a real failure, or a record that cannot be read, behaves as before."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_run, landing_integrity as li, landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit import ledger_test_freshness
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_green_leg_lands_product_paths import (  # noqa: F401
    PRODUCT,
    _claim_product,
    _leg_target,
    no_rerun,
)
from coordinator_core.ops.dispatch_emit.tests.test_ledger_halt_commits_delivered_rows import (  # noqa: F401
    RUN,
    _SID,
    _git,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

NODE = "ops/test_git_maintenance.py::test_every_tier_is_under_the_500ms_brightline"
ENTRIES = [f"91779-{i:06x}-falsifier-worktree-" for i in range(9)]
CARRIED_TESTS = {"status": "fail", "skipped": [], "run": 72, "failed": 0}


def _leak(node: str, entry: str) -> dict:
    return {"node_id": node, "message": f"managed-temp leak: {entry} left by {node}"}


def _leak_leg(**over) -> dict:
    """The case run's record shape: one test id, nine leftover entries, 72 tests run, none failed."""
    leg = {
        "status_after": "fail", "status": "fail", "failing": [NODE], "pre_existing": [],
        "failing_detail": [_leak(NODE, e) for e in ENTRIES],
        "tests_run": 72, "tests_failed": 0, "pytest_exit_code": 1, "over_budget": False,
        "measured_at": datetime.now(timezone.utc).isoformat(),
    }
    leg.update(over)
    return leg


def _write_leg(root: Path, run_id: str, record: object) -> None:
    path = measured_rev_record_path(root, run_id).parent / li.TEST_LEG_RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record if isinstance(record, str) else json.dumps(record), encoding="utf-8")


def _entries_named(advisory: list, node: str = NODE) -> str:
    return " ".join(a["detail"] for a in advisory if a["path"] == node)


GATE_RUN = "run-leak"
GATE_PARAMS = {"inline_review": reviewed(tests=CARRIED_TESTS)}


def test_leak_only_leg_clears_the_gate_with_every_entry_in_the_advisory(repo):  # noqa: F811
    _write_leg(repo, GATE_RUN, _leak_leg())
    findings, check = li.landing_test_gate(repo, GATE_PARAMS, GATE_RUN)
    assert not findings and check == "pass-on-retest"
    assert [a["path"] for a in findings.leak_advisory] == [NODE]
    assert findings.leak_advisory[0]["reason"] == ltt.MANAGED_TEMP_LEAK_REASON
    assert all(e in findings.leak_advisory[0]["detail"] for e in ENTRIES)


def test_the_second_leak_form_names_its_entry(repo):  # noqa: F811
    detail = [{"node_id": "managed-temp:stray-dir", "message": "managed-temp leak: stray-dir left in session Temp"}]
    _write_leg(repo, GATE_RUN, _leak_leg(failing=["managed-temp:stray-dir"], failing_detail=detail))
    findings, check = li.landing_test_gate(repo, GATE_PARAMS, GATE_RUN)
    assert not findings and check == "pass-on-retest"
    assert findings.leak_advisory[0]["path"] == "managed-temp:stray-dir"
    assert findings.leak_advisory[0]["detail"].endswith(": stray-dir")


def test_the_claim_in_params_with_no_record_names_no_leak(repo):  # noqa: F811
    findings, check = li.landing_test_gate(repo, GATE_PARAMS, GATE_RUN)
    assert not findings.leak_advisory and (check, list(findings)) == ("pass-on-retest", [])


def _real_failure(leg: dict) -> dict:
    leg = copy.deepcopy(leg)
    leg["failing"].append("tests/test_real.py::test_broken")
    leg["failing_detail"].append({"node_id": "tests/test_real.py::test_broken", "message": "AssertionError"})
    leg["tests_failed"] = 1
    return leg


def _uncounted_failure(leg: dict) -> dict:
    leg = copy.deepcopy(leg)
    leg["failing"].append("tests/test_real.py::test_broken")
    return leg


@pytest.mark.parametrize("make", [
    lambda: _real_failure(_leak_leg()),
    lambda: _uncounted_failure(_leak_leg()),
    lambda: _leak_leg(failing_detail=[{"node_id": NODE, "message": "boom"}]),
    lambda: _leak_leg(failing_detail=[*[_leak(NODE, e) for e in ENTRIES], {"node_id": NODE, "message": "boom"}]),
    lambda: _leak_leg(tests_run=0),
    lambda: _leak_leg(tests_run=None),
    lambda: _leak_leg(tests_failed=2),
    lambda: _leak_leg(timeout={"cause": "budget", "tests_completed": 3}),
    lambda: _leak_leg(over_budget=True),
    lambda: _leak_leg(incomplete_evidence="incomplete evidence: failing ids unavailable"),
    lambda: _leak_leg(status_after="error", status="error"),
    lambda: _leak_leg(failing=[]),
    lambda: _leak_leg(failing_detail=[]),
], ids=["real-failure", "id-with-no-leak-message", "no-leak-message", "leak-plus-other-message", "zero-tests",
        "unobserved-count", "failed-count", "timeout", "over-budget", "incomplete", "error-status", "no-ids",
        "no-detail"])
def test_a_leg_that_is_not_leak_only_refuses_as_before(repo, make):  # noqa: F811
    _write_leg(repo, GATE_RUN, make())
    findings, check = li.landing_test_gate(repo, GATE_PARAMS, GATE_RUN)
    assert not getattr(findings, "leak_advisory", ()) and (findings or check != "pass-on-retest")


@pytest.mark.parametrize("record", ["{not json", "[1]"])
def test_an_unreadable_or_non_object_record_names_no_leak(repo, record):  # noqa: F811
    _write_leg(repo, GATE_RUN, record)
    findings, check = li.landing_test_gate(repo, GATE_PARAMS, GATE_RUN)
    assert not findings.leak_advisory and (check, list(findings)) == ("pass-on-retest", [])


def test_a_leak_beside_a_failing_node_the_run_names_elsewhere_refuses(repo):  # noqa: F811
    _write_leg(repo, GATE_RUN, _leak_leg())
    params = {"inline_review": reviewed(tests={**CARRIED_TESTS, "failed": 1}), "failed_tests": ["tests/test_real.py::test_broken"]}
    findings, check = li.landing_test_gate(repo, params, GATE_RUN)
    assert not findings.leak_advisory and check == li.UNKNOWN_ONLY and findings.unknown_ids


def test_a_leg_older_than_the_measured_revision_clears_nothing(repo):  # noqa: F811
    _write_leg(repo, GATE_RUN, _leak_leg(measured_at="2020-01-01T00:00:00+00:00"))
    measured_rev_record_path(repo, GATE_RUN).write_text("{}", encoding="utf-8")
    findings, check = li.landing_test_gate(repo, GATE_PARAMS, GATE_RUN)
    assert check == ltt.ZERO_FAIL_CHECK and findings and not findings.leak_advisory


def test_a_leak_only_leg_still_vouches_for_the_ledger_stamp(repo):  # noqa: F811
    _write_leg(repo, RUN, _leak_leg())
    assert ledger_test_freshness._leg_measured_at(repo, RUN) is not None
    _write_leg(repo, RUN, _real_failure(_leak_leg()))
    assert ledger_test_freshness._leg_measured_at(repo, RUN) is None


def _land(repo, leg, **tests):  # noqa: F811
    """dispatch.land_run at default parameters; the leg record is written after the run's edits, as a real leg is."""
    _leg_target(repo)
    _claim_product(repo)
    journaled_write(repo, RUN, "a.py", "A = 1\n")
    journaled_write(repo, RUN, "b.py", "B = 1\n")
    _write_leg(repo, RUN, {**leg, "measured_at": datetime.now(timezone.utc).isoformat()} if isinstance(leg, dict) else leg)
    verdict = {"items": [{"id": i, "status": "met", "evidence": "verified"} for i in ("R1", "R2", "R3")]}
    params = {
        "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(tests={**CARRIED_TESTS, **tests}),
        "session_id": _SID, "ledger_verdict": verdict,
    }
    return land_run._handler(params, repo_root=repo / ".git")


def test_land_run_lands_a_leak_only_run_and_the_reply_names_the_test_and_every_entry(repo, no_rerun):  # noqa: F811
    out = _land(repo, _leak_leg())
    assert out["committed"] is True, out
    assert set(PRODUCT) <= set(_git(repo, "show", "--name-only", "--format=", out["sha"]).split())
    named = _entries_named(out["advisory"])
    assert all(e in named for e in ENTRIES), out["advisory"]


def test_land_run_refuses_a_leak_beside_a_real_failing_test_and_commits_nothing(repo, no_rerun):  # noqa: F811
    out = _land(repo, _real_failure(_leak_leg()), failed=1)
    assert not out.get("committed") and not out.get("advisory"), out
    assert _git(repo, "log", "-1", "--format=%s").strip() == "test module"


def test_land_run_refuses_when_the_record_is_unreadable_and_commits_nothing(repo, no_rerun):  # noqa: F811
    out = _land(repo, "{not json")
    assert not out.get("committed") and not out.get("advisory"), out
    assert _git(repo, "log", "-1", "--format=%s").strip() == "test module"
