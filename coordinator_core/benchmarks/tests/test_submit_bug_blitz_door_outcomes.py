"""The bug-blitz submit falsifier: the outcome classifier on both sides of each decision, the report shapes of the
op-leg measurement and the door-outcome driver."""

from __future__ import annotations

import json
import os
import shutil

import pytest

from coordinator_core.benchmarks import submit_bug_blitz_door_outcomes as bench

_FAIL_OPEN = json.dumps(
    {"systemMessage": "coordinator: guard not evaluated, command allowed. The coordinator engine did not answer in time; "
                      "it may be busy or stuck. Retry."}
)
_ADVISORY = json.dumps(
    {"systemMessage": "coordinator: the engine gave no answer in time for the bug-blitz submit; rows may be minted - "
                      "re-submit the identical call from the same session, it reuses an unfired mint, else it mints afresh."}
)
_DENY = json.dumps(
    {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                            "permissionDecisionReason": "Check out a work branch.\nInstead: Submit shape: Workflow(...)."}}
)
_MINTED = json.dumps(
    {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                            "additionalContext": "Submitted to the engine as run 20261201T153422Z. It runs in the background."}}
)
_SPOOLED = json.dumps({"systemMessage": "coordinator: SPOOLED as abc123; it fires once the engine is warm."})


@pytest.mark.complete
def test_the_fail_open_envelope_and_an_empty_reply_are_silent_allows() -> None:
    assert bench.classify_outcome(_FAIL_OPEN) == "silent_allow"
    assert bench.classify_outcome("") == "silent_allow"
    assert bench.classify_outcome("not json at all") == "silent_allow"


@pytest.mark.complete
def test_a_fail_open_text_stays_silent_even_when_it_names_a_cause_and_a_retry() -> None:
    text = json.dumps({"systemMessage": "guard not evaluated, command allowed: the engine did not answer in time; re-submit."})
    assert bench.classify_outcome(text) == "silent_allow"


@pytest.mark.complete
def test_an_advisory_naming_the_cause_and_the_remedy_is_a_named_cause_refusal() -> None:
    assert bench.classify_outcome(_ADVISORY) == "refused_named_cause"
    assert bench.classify_outcome(_DENY) == "refused_named_cause"


@pytest.mark.complete
def test_an_allow_naming_neither_a_run_nor_a_remedy_is_silent() -> None:
    bare = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}})
    assert bench.classify_outcome(bare) == "silent_allow"
    assert bench.classify_outcome(json.dumps({"systemMessage": "the engine did not answer in time"})) == "silent_allow"


@pytest.mark.complete
def test_a_run_and_a_spool_are_told_apart_from_the_rest() -> None:
    assert bench.classify_outcome(_MINTED) == "minted"
    assert bench.classify_outcome(_SPOOLED) == "spooled"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_op_legs_report_every_leg_a_total_and_the_resubmit_probe() -> None:
    report = bench.measure_legs(runs=1, targets=3)

    assert set(report["legs"]) == {*bench.OP_LEGS, "other"}
    assert report["total_ms"]["median"] > 0
    assert report["total_ms"]["max"] >= report["total_ms"]["median"]
    assert report["under_bar"] is (report["total_ms"]["max"] < bench.BAR_MS)
    assert report["largest_leg"] in report["legs"]
    assert set(report["resubmit"]) == {"first_new_rows", "first_new_run_dirs", "new_rows", "new_run_dirs", "same_script"}
    assert report["resubmit"]["first_new_run_dirs"] == 1
    assert report["resubmit"]["new_run_dirs"] == 0
    assert report["resubmit"]["new_rows"] == 0
    assert report["resubmit"]["same_script"] is True


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.skipif(os.name == "nt", reason="the door outcome driver is the POSIX door")
@pytest.mark.skipif(not (shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")), reason="no C compiler")
def test_the_door_driver_mints_the_control_and_classifies_each_starved_reply() -> None:
    report = bench.measure_outcomes(legs=("engine_32004", "peer_death"))

    assert report["control_minted"] is True
    assert [r["leg"] for r in report["rows"]] == [bench.CONTROL_LEG, "engine_32004", "peer_death"]
    for row in report["rows"]:
        assert row["outcome"] == bench.classify_outcome(row["reply"])
        assert row["reply"].strip()
    starved = [r for r in report["rows"] if r["leg"] != bench.CONTROL_LEG]
    assert report["silent_allow"] == sum(r["outcome"] == "silent_allow" for r in starved)
    assert sum(report["counts"].values()) == len(starved)
