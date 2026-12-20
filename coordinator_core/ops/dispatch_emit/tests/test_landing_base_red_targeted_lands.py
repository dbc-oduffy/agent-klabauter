"""A targeted red the run's own test leg measured red at the run base is reported pre-existing, never refused;
a red with no such measurement, or one the leg could not verify or saw pass at base, still refuses."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import landing_integrity as li
from coordinator_core.ops.dispatch_emit import landing_retest as lr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_landing_integrity import (  # noqa: F401
    _git,
    repo,
)

RUN = "r1"
NODES = [f"pkg/tests/test_prep.py::test_case_{i}" for i in range(6)]
OTHER = "pkg/tests/test_prep.py::test_other"


def _leg(root, **fields) -> None:
    path = measured_rev_record_path(root, RUN).parent / ltt.TEST_LEG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"status_after": "fail", "tests_run": 80, "failing": list(NODES), "pre_existing": [],
              "passed_at_base": [], "unverified_at_base": [], **fields}
    path.write_text(json.dumps(record), encoding="utf-8")


def _recorded_fail(root, failed) -> None:
    path = lr.fresh_verdict_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": RUN, "status": "fail", "tests": ["pkg/tests/test_prep.py"],
                                "export": {"status": "fail", "failed_tests": list(failed)}}), encoding="utf-8")


_PARAMS = {"targeted_tests": {"status": "fail", "tests_failed": 1, "baseline": None}}


def test_leg_measured_base_red_nodes_are_reported_pre_existing_at_default_arguments(tmp_path):
    _recorded_fail(tmp_path, NODES)
    _leg(tmp_path, pre_existing=list(NODES))

    findings, check = li.landing_test_gate(tmp_path, dict(_PARAMS), RUN)

    assert list(findings) == [] and check == "pre-existing-only"
    assert set(findings.foreign_evidence) == set(NODES)


def test_a_node_the_leg_could_not_verify_at_base_stays_unknown(tmp_path):
    _recorded_fail(tmp_path, NODES)
    _leg(tmp_path, pre_existing=list(NODES), unverified_at_base=[NODES[0]])

    findings, check = li.landing_test_gate(tmp_path, dict(_PARAMS), RUN)

    assert check == ltt.UNKNOWN_ONLY and NODES[0] in findings.unknown_ids


@pytest.mark.parametrize("key", ["passed_at_base", "run_caused"])
def test_a_node_green_at_base_is_never_credited(tmp_path, key):
    _recorded_fail(tmp_path, NODES)
    _leg(tmp_path, pre_existing=list(NODES), **{key: [NODES[1]]})

    findings, check = li.landing_test_gate(tmp_path, dict(_PARAMS), RUN)

    assert check == ltt.UNKNOWN_ONLY and NODES[1] in findings.unknown_ids
    assert not getattr(findings, "foreign_evidence", None)


def test_a_failing_node_the_leg_did_not_measure_red_keeps_the_gate_open(tmp_path):
    _recorded_fail(tmp_path, [*NODES, OTHER])
    _leg(tmp_path, pre_existing=list(NODES), failing=[*NODES, OTHER])

    findings, check = li.landing_test_gate(tmp_path, dict(_PARAMS), RUN)

    assert check == ltt.UNKNOWN_ONLY and findings.unknown_ids == [OTHER]


def test_leg_base_red_ignores_a_pass_record_and_an_unreadable_list():
    assert ltt.leg_base_red({"status_after": "pass", "pre_existing": NODES, "failing": NODES}) == set()
    assert ltt.leg_base_red({"status_after": "fail", "pre_existing": "x", "failing": NODES}) == set()
    assert ltt.leg_base_red(None) == set()
    assert ltt.leg_base_red({"status_after": "fail", "pre_existing": NODES, "failing": NODES}) == set(NODES)


def _retest_caused(repo, caused) -> None:
    record = {
        "run_id": RUN, "head": _git(["rev-parse", "HEAD"], repo), "status": "fail", "tests": ["pkg/tests/test_prep.py"],
        "tests_run": 80, "tests_failed": len(caused),
        "baseline": {"caused": list(caused), "pre_existing": [], "foreign": [], "unverified": []},
        "covered": lr.landing_fingerprint(repo, ["ok.py"]),
    }
    path = lr.fresh_verdict_path(repo, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


def test_a_retest_record_naming_the_nodes_caused_lands_when_the_leg_measured_them_red_at_base(repo):
    (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
    _retest_caused(repo, NODES)
    _leg(repo, pre_existing=list(NODES))

    findings, check = li.landing_test_gate(repo, {}, RUN, ["ok.py"])

    assert list(findings) == [] and check == "pre-existing-only"
    assert findings.foreign_evidence and set(findings.foreign_evidence) <= set(NODES)


def test_a_retest_record_naming_the_nodes_caused_still_refuses_without_leg_base_evidence(repo):
    (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
    _retest_caused(repo, NODES)
    _leg(repo, pre_existing=[], unverified_at_base=list(NODES))

    findings, check = li.landing_test_gate(repo, {}, RUN, ["ok.py"])

    assert check == "failed" and [f.reason for f in findings] == [ltt.TARGETED_TESTS_FAILED]


#: Run 513add's recorded test-leg shape: four failing ids, none measured at the run base.
_RUN_513ADD_IDS = [
    "coordinator_core/ops/dispatch_emit/tests/test_emit.py::test_multi_row_wave_never_uses_parallel_wrap",
    "coordinator_core/ops/dispatch_emit/tests/test_emit.py::test_plan_body_write_row_derives_enricher_agent_type",
    "coordinator_core/ops/dispatch_emit/tests/test_emit.py::test_problem_set_write_row_derives_enricher_agent_type",
    "coordinator_core/ops/dispatch_emit/tests/test_emit.py::test_dispatch_emit_refuses_malformed_request_without_raising"
    "[params2-target_root must be a string]",
]


@pytest.mark.parametrize("measured", [False, True])
def test_the_513add_record_shape_refuses_only_while_base_is_unmeasured(repo, measured):
    (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
    _retest_caused(repo, _RUN_513ADD_IDS)
    _leg(repo, failing=list(_RUN_513ADD_IDS),
         pre_existing=list(_RUN_513ADD_IDS) if measured else [],
         unverified_at_base=[] if measured else list(_RUN_513ADD_IDS))

    findings, check = li.landing_test_gate(repo, {}, RUN, ["ok.py"])

    if measured:
        assert list(findings) == [] and check == "pre-existing-only"
    else:
        assert check == "failed" and [f.reason for f in findings] == [ltt.TARGETED_TESTS_FAILED]


def _manifest(root, ids) -> None:
    (root / ".baseline-reds.json").write_text(json.dumps({"test_ids": list(ids)}), encoding="utf-8")


def test_a_failing_id_listed_in_the_baseline_reds_manifest_does_not_refuse(tmp_path):
    _recorded_fail(tmp_path, [OTHER])
    assert li.landing_test_gate(tmp_path, dict(_PARAMS), RUN)[1] == ltt.UNKNOWN_ONLY
    _manifest(tmp_path, [OTHER])

    findings, check = li.landing_test_gate(tmp_path, dict(_PARAMS), RUN)

    assert list(findings) == [] and check != "failed"


def test_the_manifest_is_read_from_disk_and_a_param_cannot_stand_in_for_it(tmp_path):
    _recorded_fail(tmp_path, [OTHER])
    params = {**_PARAMS, "baseline_reds": {"test_ids": [OTHER]}}

    findings, check = li.landing_test_gate(tmp_path, params, RUN)

    assert check == ltt.UNKNOWN_ONLY and OTHER in findings.unknown_ids


def test_a_manifest_id_in_a_file_the_retest_did_not_run_is_not_cleared(tmp_path):
    other_file = "pkg/tests/test_not_run.py::test_x"
    _manifest(tmp_path, [other_file])
    verdict = {"tests": ["pkg/tests/test_prep.py"]}

    assert ltt.base_red_cleared(tmp_path, {}, verdict) == set()
    assert ltt.base_red_cleared(tmp_path, {}, {"tests": ["pkg/tests/test_not_run.py"]}) == {other_file}


def test_an_id_the_retest_names_caused_still_refuses_when_the_manifest_lists_it(repo):
    (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
    _retest_caused(repo, [OTHER])
    _manifest(repo, [OTHER])

    findings, check = li.landing_test_gate(repo, {}, RUN, ["ok.py"])

    assert check == "failed" and [f.reason for f in findings] == [ltt.TARGETED_TESTS_FAILED]
