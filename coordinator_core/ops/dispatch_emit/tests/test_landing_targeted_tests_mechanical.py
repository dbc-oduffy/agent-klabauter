"""The re-verify and zero-fail test-evidence kinds are remedied by the in-run retest step, and a re-verify
scope clause carries the tier markers."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit import reverify_delivery as rd
from coordinator_core.ops.dispatch_emit.landing_refusal_kinds import NO_TARGETED_TESTS

REMEDY = "landing-runs-targeted-retest"
_DECLARED = {"targeted_test_paths": ["tests/test_declared.py"]}
KINDS = (
    ltt.REVIEW_REVERIFY_FAILED, ltt.REVIEW_REVERIFY_INDETERMINATE, ltt.REVERIFY_INDETERMINATE,
    ltt.ZERO_FAIL_UNATTRIBUTED, ltt.LEG_TIMED_OUT,
)


@pytest.fixture(autouse=True)
def _kinds_registered(monkeypatch):
    for kind in KINDS:
        if not hrc.is_mechanical(kind):
            monkeypatch.setitem(hrc.HALT_REMEDY, kind, (hrc.MECHANICAL, REMEDY))


def test_indeterminate_reverify_record_is_a_finding_the_retest_remedies():
    params = {"inline_review": {"reverify": {"status_after": "indeterminate", "reverify_error": "runner died"}}}
    findings = ltt.reverify_red_findings(".", params, ["a.py"])
    assert [f.reason for f in findings] == [ltt.REVIEW_REVERIFY_INDETERMINATE]
    step = ltt.retest_step(findings, params)
    assert step["kind"] == ltt.REVIEW_REVERIFY_INDETERMINATE and step["remedy"] == REMEDY
    assert step["exhausted"] is False and step["attempt"] == 1


def test_red_reverify_naming_no_test_is_a_finding_the_retest_remedies():
    params = {"inline_review": {"reverify": {"status_after": "fail"}}}
    findings = ltt.reverify_red_findings(".", params, ["a.py"])
    assert [f.reason for f in findings] == [ltt.REVIEW_REVERIFY_FAILED]
    assert ltt.retest_step(findings, params)["kind"] == ltt.REVIEW_REVERIFY_FAILED


def test_zero_fail_verdict_is_a_finding_the_retest_remedies():
    findings, check = ltt.failed_targeted_tests({"status": "fail", "tests_failed": 0, "baseline": None})
    assert check == ltt.ZERO_FAIL_CHECK and [f.reason for f in findings] == [ltt.ZERO_FAIL_UNATTRIBUTED]
    assert ltt.retest_step(findings, _DECLARED)["kind"] == ltt.ZERO_FAIL_UNATTRIBUTED


_FORCED_RC_VERDICT = {"status": "fail", "tests_run": 89, "tests_failed": 1, "baseline": None}


def test_forced_rc_floor_retest_reruns_the_declared_targeted_set():
    findings, check = ltt.failed_targeted_tests(dict(_FORCED_RC_VERDICT))
    assert check == ltt.ZERO_FAIL_CHECK and [f.reason for f in findings] == [ltt.ZERO_FAIL_UNATTRIBUTED]
    assert "1 failed" not in findings[0].detail
    step = ltt.retest_step(findings, _DECLARED)
    assert step["kind"] == ltt.ZERO_FAIL_UNATTRIBUTED and step["remedy"] == REMEDY
    assert step["nodes"] == ["tests/test_declared.py"]
    assert "--tests tests/test_declared.py" in step["command"] and step["exhausted"] is False


def test_forced_rc_floor_with_nothing_derivable_is_classified_not_an_empty_step():
    findings, _ = ltt.failed_targeted_tests(dict(_FORCED_RC_VERDICT))
    step = ltt.retest_step(findings, {})
    assert step["kind"] == NO_TARGETED_TESTS and step["nodes"] == [] and step["exhausted"] is True


def test_a_targeted_failure_naming_a_node_keeps_its_node_and_kind():
    finding = ltt.Finding("tests/test_x.py", ltt.TARGETED_TESTS_FAILED, "failing: tests/test_x.py::test_a")
    step = ltt.retest_step([finding], _DECLARED)
    assert step["kind"] == ltt.TARGETED_TESTS_FAILED and step["nodes"] == ["tests/test_x.py::test_a"]


def _timeout_verdict(cause: str = "deadline", **extra) -> dict:
    return {
        "status": "error", "tests_run": 129, "tests_failed": 0,
        "timeout": {"cause": cause, "tests_completed": 129, "node_in_progress": "x::y", "budget_s": 540},
        **extra,
    }


@pytest.mark.parametrize("cause", ["deadline", "killed"])
def test_timeout_verdict_is_a_named_finding_the_retest_remedies(cause):
    findings, check = ltt.failed_targeted_tests(_timeout_verdict(cause))
    assert check == "failed" and [f.reason for f in findings] == [ltt.LEG_TIMED_OUT]
    detail = findings[0].detail
    assert "129" in detail and cause in detail and "x::y" in detail and "540" in detail
    assert ltt.retest_step(findings, {})["kind"] == ltt.LEG_TIMED_OUT
    refusing, advisory = ltt.split_test_advisory(findings)
    assert not refusing and advisory == findings


@pytest.mark.parametrize("status", ["fail", "error", "pass", None])
def test_timeout_block_wins_over_status_and_baseline(status):
    verdict = _timeout_verdict(status=status, baseline={"caused": ["a.py::t"]})
    findings, check = ltt.failed_targeted_tests(verdict)
    assert check == "failed" and [f.reason for f in findings] == [ltt.LEG_TIMED_OUT]


def test_verdict_without_a_timeout_block_keeps_its_old_reading():
    plain = {"status": "error", "tests_run": 129, "tests_failed": 0}
    findings, _ = ltt.failed_targeted_tests(plain)
    assert ltt.LEG_TIMED_OUT not in [f.reason for f in findings]
    findings, _ = ltt.failed_targeted_tests({**plain, "timeout": "deadline"})
    assert ltt.LEG_TIMED_OUT not in [f.reason for f in findings]


def test_indeterminate_status_before_is_a_finding_the_retest_remedies():
    findings, check = ltt.failed_targeted_tests(
        {"status": "fail", "status_before": ltt.REVERIFY_INDETERMINATE, "reverify_error": "boom"},
    )
    assert check == "failed" and [f.reason for f in findings] == [ltt.REVIEW_REVERIFY_INDETERMINATE]
    assert ltt.retest_step(findings, {})["remedy"] == REMEDY


def test_step_exhausts_only_when_a_retest_would_repeat_its_witness():
    findings = [ltt.zero_fail_finding("d")]
    witness = ltt.retest_step(findings, _DECLARED)["witness"]
    spent = {**_DECLARED, ltt.RETEST_ATTEMPTS_PARAM: 1, ltt.RETEST_WITNESS_PARAM: witness}
    assert ltt.retest_step(findings, spent)["exhausted"] is True
    assert ltt.retest_step(findings, {**_DECLARED, ltt.RETEST_ATTEMPTS_PARAM: 1})["exhausted"] is False
    assert ltt.retest_step(
        findings, {**_DECLARED, ltt.RETEST_ATTEMPTS_PARAM: 1, ltt.RETEST_WITNESS_PARAM: "other"},
    )["exhausted"] is False


def test_step_names_the_red_reverify_test_file_as_its_node():
    finding = ltt.reverify_failed_finding("tests/test_x.py", "tests/test_x.py::t; re-run: x")
    step = ltt.retest_step([finding], {})
    assert step["nodes"] == ["tests/test_x.py::t"] and "--tests tests/test_x.py" in step["command"]


def test_a_finding_of_no_test_evidence_kind_yields_no_step():
    assert ltt.retest_step([ltt.Finding("p", "peer-contested", "d")], {}) is None


def _fresh(**baseline):
    return {"baseline": {"base_sha": "b" * 40, **baseline}}


def test_unattributed_refusal_detail_carries_the_node_id():
    findings, _ = ltt.failed_targeted_tests({"status": "fail", "tests_failed": 1}, nodes=["t/test_x.py::test_a"])
    assert "failing: t/test_x.py::test_a" in findings[0].detail and ltt.NO_NODE_RECORDED not in findings[0].detail


def test_reverify_helpers_split_clean_pass_from_named_failure():
    clean = {"inline_review": {ltt.REVERIFY_KEY: {"status_after": "pass", "failing": []}}}
    red = {"inline_review": {ltt.REVERIFY_KEY: {"status_after": "fail", "failing": ["a.py::t"]}}}
    assert ltt.reverify_passed_clean(clean) and ltt.reverify_failing_nodes(clean) == []
    assert not ltt.reverify_passed_clean(red) and ltt.reverify_failing_nodes(red) == ["a.py::t"]
    assert not ltt.reverify_passed_clean({})


def test_base_check_red_reads_head_red_and_names_head_sha():
    fresh = _fresh(head_red=["t.py::a"], head_sha="1234567890abcdef")
    red, note = ltt.base_check_red(fresh, ["t.py::a", "t.py::b"])
    assert red == {"t.py::a"}
    assert note == "base check: ran 2 caused id(s) at HEAD 1234567890: 1 red there (pre_existing), 1 green (caused)"


def test_base_check_red_measured_empty_means_all_green_caused():
    red, note = ltt.base_check_red(_fresh(head_red=[], head_sha="abc"), ["t.py::a"])
    assert red == set() and "0 red there" in note and "1 green (caused)" in note


@pytest.mark.parametrize("fresh", [None, {}, {"baseline": None}, _fresh(), _fresh(head_red="t.py::a")])
def test_base_check_red_unmeasured_id_stays_caused_and_names_retest(fresh):
    red, note = ltt.base_check_red(fresh, ["t.py::a"])
    assert red == set() and "retest owed" in note


def test_base_check_red_no_ids_is_silent():
    assert ltt.base_check_red(_fresh(head_red=["x"]), []) == (set(), "")


def test_base_check_red_spawns_nothing(monkeypatch):
    import subprocess

    def boom(*a, **k):
        raise AssertionError("spawn on the op path")

    monkeypatch.setattr(subprocess, "Popen", boom)
    assert ltt.base_check_red(_fresh(head_red=["t.py::a"], head_sha="s"), ["t.py::a"])[0] == {"t.py::a"}
    assert ltt.owed_check_cleared(_fresh(owed_cleared=["t.py::a"]), ["t.py::a"]) == {"t.py::a"}


def test_owed_check_cleared_returns_only_named_measured_ids():
    fresh = _fresh(owed_cleared=["t.py::a", "t.py::z"])
    assert ltt.owed_check_cleared(fresh, ["t.py::a", "t.py::b"]) == {"t.py::a"}


@pytest.mark.parametrize("fresh", [None, {}, _fresh(), _fresh(owed_cleared=[])])
def test_owed_check_cleared_unmeasured_is_empty(fresh):
    assert ltt.owed_check_cleared(fresh, ["t.py::a"]) == set()


def test_in_op_export_helpers_are_gone():
    assert not hasattr(ltt, "_ran_in_export") and not hasattr(ltt, "OWED_CHECK_SECS")
    assert (ltt.HEAD_RED_KEY, ltt.OWED_CLEARED_KEY) == ("head_red", "owed_cleared")


def test_peer_hunk_owners_reads_the_measured_record_and_is_empty_without_peers():
    measured = {"peer_hunks": {"a.py": {"owner": "run-p", "lines": "2", "split": True}, "b.py": {"lines": "1"}}}
    assert ltt.peer_hunk_owners(measured) == {"a.py": "run-p"}
    assert ltt.peer_hunk_owners({}) == {} and ltt.peer_hunk_owners(None) == {}


def test_a_failed_targeted_finding_names_the_peer_run_and_other_findings_pass_through():
    failed = ltt.Finding("t.py", ltt.TARGETED_TESTS_FAILED, "t.py::a")
    other = ltt.Finding("x.py", ltt.INVARIANT_UNMEASURED, "no test ran")
    out = ltt.tag_findings_with_peer_owners([failed, other], {"a.py": "run-p"})
    assert "a.py (run run-p)" in out[0].detail and out[0].detail.startswith("t.py::a; ")
    assert "not caused by this run" in out[0].detail
    assert out[1] == other


def test_no_peer_owners_leaves_findings_untouched():
    failed = ltt.Finding("t.py", ltt.TARGETED_TESTS_FAILED, "t.py::a")
    assert ltt.tag_findings_with_peer_owners([failed], {}) == [failed]


def _tf(*ids):
    return ltt.tests_failed_finding(ids[0].split("::")[0], "; ".join(ids))


def test_caused_only_reports_base_red_and_refuses_the_rest():
    red_only, mixed, green = _tf("t.py::a"), _tf("u.py::a", "u.py::b"), _tf("v.py::c")
    refusing, reported = ltt.caused_only([red_only, mixed, green], {"t.py::a", "u.py::a"})
    assert reported == [red_only] and refusing == [mixed, green]
    assert ltt.advisory_entries(reported)[0]["detail"] == "t.py::a"


def test_caused_only_keeps_a_finding_naming_no_node_and_other_reasons():
    bare = ltt.tests_failed_finding("t.py", "")
    other = ltt.Finding("t.py", ltt.INVARIANT_UNMEASURED, "t.py::a")
    assert ltt.caused_only([bare, other], {"t.py::a"}) == ([bare, other], [])


def _carried(**baseline):
    return {"status": "fail", "baseline": {"caused": [], "foreign": ["t.py::a"], **baseline}}


def test_carried_id_nothing_measured_is_unrun_owed_not_a_finding():
    assert ltt.failed_targeted_tests(_carried(), measured=False) == ([], ltt.UNRUN_OWED)


def test_carried_id_measured_green_at_base_is_still_a_finding():
    findings, check = ltt.failed_targeted_tests(_carried(head_red=[]), measured=False)
    assert check == "failed" and [f.reason for f in findings] == [ltt.TARGETED_TESTS_FAILED]


def test_carried_id_measured_red_at_base_is_not_refused():
    assert ltt.failed_targeted_tests(_carried(head_red=["t.py::a"]), measured=False) == ([], "pre-existing-only")


def test_scope_clause_carries_the_tier_markers_only_when_it_runs_tests():
    clause = rd._scope_clause(["coordinator_core/tests/test_a.py"], "", "abc")
    assert '-m "not pending_fix and not designed_red"' in clause
    assert "pending_fix" not in rd._scope_clause([], "", "abc")


_SUMMARY = "all 13 failed + 1 setup error"
_PYTEST_OUT = (
    "=========== short test summary info ===========\n"
    "FAILED t/test_reader.py::test_reads_data - assert 'x' == 'ok'\n"
    "ERROR t/test_broken.py\n"
    f"FAILED {_SUMMARY}\n"
    f"ERROR {_SUMMARY} - boom\n"
    "FAILED t/test_p.py::test_param[a b] - AssertionError\n"
)


def test_failing_ids_drop_a_summary_line_and_keep_node_ids_and_collection_errors():
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    assert cov.failing_ids(_PYTEST_OUT) == (
        "t/test_reader.py::test_reads_data", "t/test_broken.py", "t/test_p.py::test_param[a b]",
    )
    assert cov.failing_ids(f"FAILED {_SUMMARY}\n") == ()


@pytest.mark.spawns_process
def test_landing_overlay_verdict_never_names_a_summary_line_as_a_failing_id(tmp_path, monkeypatch):
    import subprocess
    import tempfile

    session_temp = tmp_path / "session-temp"
    session_temp.mkdir()
    for name in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(name, str(session_temp))
    monkeypatch.setattr(tempfile, "tempdir", None)

    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
    from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import READER, _repo

    root, head = _repo(tmp_path)
    real = cov._run

    def fake(argv, cwd, timeout, **kw):
        if "pytest" in argv:
            return subprocess.CompletedProcess(argv, 1, f"FAILED {_SUMMARY}\n", "")
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(cov, "_run", fake)
    out = cov.verify(root, "run1", head, [READER])

    assert not out.failing and f"--tests {_SUMMARY}" not in out.detail, out


def test_a_zero_collected_verdict_is_typed_and_its_cause_names_argv_cwd_and_interpreter():
    verdict = {"tests_run": 0, ltt.ZERO_RUN_CAUSE_KEY: ltt.ZERO_RUN_COLLECTION,
               "pytest_argv": [["-rfE", "t/test_a.py"]], "interpreter": "py-x", "cwd": "wd-y"}
    assert ltt.is_zero_collected(verdict)
    cause = ltt.zero_collected_cause(verdict)
    assert "-rfE t/test_a.py" in cause and "interpreter: py-x" in cause and "cwd: wd-y" in cause
    assert not ltt.is_zero_collected({**verdict, "tests_run": 3})


def test_forced_rc_floor_finding_records_its_cause_as_a_field():
    verdict = {"status": "fail", "tests_failed": 1, "tests_run": 23,
               "summary": "[forced-exit] rc=1: guard killed the leg | y"}
    assert ltt.is_forced_rc_floor(verdict)
    findings, check = ltt.failed_targeted_tests(verdict)
    assert check == ltt.ZERO_FAIL_CHECK and findings[0].forced_exit_cause == "guard killed the leg"
    unnamed, _ = ltt.failed_targeted_tests({**verdict, "summary": ""})
    assert unnamed[0].forced_exit_cause.startswith("unrecorded (no [forced-exit] line")


@pytest.mark.parametrize("patch", [
    {"tests_failed": 2}, {"tests_run": 0}, {"failed_tests": ["t.py::a"]}, {"baseline": {"caused": []}}, {"status": "error"},
])
def test_is_forced_rc_floor_is_false_off_the_synthetic_shape(patch):
    assert not ltt.is_forced_rc_floor({"status": "fail", "tests_failed": 1, "tests_run": 23, **patch})


_FLOOR = {"status": "fail", "tests_run": 118, "tests_failed": 1}


@pytest.mark.parametrize("count", [None, 1])
def test_landing_gate_passes_a_forced_rc_floor_with_no_node_and_no_leg_record(tmp_path, count):
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    (tmp_path / ".git").mkdir()
    findings, check = li.landing_test_gate(tmp_path, {"targeted_tests": {**_FLOOR, "tests_failed": count}}, "r1")
    assert (list(findings), check) == ([], "pass-on-retest")
    assert findings.forced_exit_cause.startswith("unrecorded (no [forced-exit] line")


@pytest.mark.parametrize("patch", [
    {"failed_tests": ["t.py::test_x"]}, {"tests_failed": 2}, {"baseline": {"caused": ["t.py::test_x"]}},
])
def test_landing_gate_still_refuses_a_forced_rc_verdict_that_names_a_failure(tmp_path, patch):
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    (tmp_path / ".git").mkdir()
    findings, check = li.landing_test_gate(tmp_path, {"targeted_tests": {**_FLOOR, **patch}}, "r1")
    assert check != "pass-on-retest" and (findings or check == li.UNKNOWN_ONLY)


def test_landing_gate_clears_a_literal_zero_count_with_no_node_and_no_red_leg(tmp_path):
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    (tmp_path / ".git").mkdir()
    findings, check = li.landing_test_gate(tmp_path, {"targeted_tests": {**_FLOOR, "tests_failed": 0}}, "r1")
    assert (list(findings), check) == ([], "pass-on-retest")


def test_landing_gate_refuses_a_literal_zero_count_against_a_red_leg(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(li, "_test_leg_red", lambda *_a: True)
    monkeypatch.setattr(li, "_test_leg_green", lambda *_a: False)
    _, check = li.landing_test_gate(tmp_path, {"targeted_tests": {**_FLOOR, "tests_failed": 0}}, "r1")
    assert check != "pass-on-retest"


def _write_leg(tmp_path, record, measured_at_offset=None):
    import json
    import os
    from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

    measured = measured_rev_record_path(tmp_path, "r1")
    measured.parent.mkdir(parents=True, exist_ok=True)
    measured.write_text("{}", encoding="utf-8")
    leg = measured.parent / ltt.TEST_LEG_FILE
    leg.write_text(json.dumps(record), encoding="utf-8")
    if measured_at_offset is not None:
        base = measured.stat().st_mtime
        os.utime(leg, (base + measured_at_offset, base + measured_at_offset))
    return measured, leg


@pytest.mark.parametrize("record, red", [
    ({"status": "fail", "tests_run": 5}, True),
    ({"status": "pass", "tests_run": 5, "failing": ["t.py::test_x"]}, True),
    ({"status": "pass", "tests_run": 5}, False),
    ({"status": "pass-with-skips", "tests_run": 5}, False),
])
def test_test_leg_red_reads_a_real_record(tmp_path, record, red):
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    _write_leg(tmp_path, record)
    assert li._test_leg_red(tmp_path, "r1") is red


def test_test_leg_red_is_false_without_a_record(tmp_path):
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    assert li._test_leg_red(tmp_path, "r1") is False


def test_landing_gate_refuses_a_literal_zero_count_against_a_real_red_leg_record(tmp_path):
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    (tmp_path / ".git").mkdir()
    _write_leg(tmp_path, {"status": "fail", "tests_run": 5, "failing": ["t.py::test_x"]})
    _, check = li.landing_test_gate(tmp_path, {"targeted_tests": {**_FLOOR, "tests_failed": 0}}, "r1")
    assert check != "pass-on-retest"


def test_leg_predates_measured_rev_by_stamp_and_by_mtime(tmp_path):
    measured, _ = _write_leg(tmp_path, {"tests_run": 0}, measured_at_offset=-100)
    assert ltt.leg_predates_measured_rev({"measured_at": "2000-01-01T00:00:00Z"}, measured) is True
    assert ltt.leg_predates_measured_rev({"measured_at": "2999-01-01T00:00:00"}, measured) is False
    assert ltt.leg_predates_measured_rev({}, measured) is True
    measured, _ = _write_leg(tmp_path, {"tests_run": 0}, measured_at_offset=100)
    assert ltt.leg_predates_measured_rev({}, measured) is False


def test_zero_test_leg_record_drops_a_stale_leg_and_keeps_a_fresh_one(tmp_path):
    from coordinator_core.ops.dispatch_emit import landing_integrity as li

    _write_leg(tmp_path, {"tests_run": 0}, measured_at_offset=-100)
    assert li._zero_test_leg_record(tmp_path, "r1") is None
    _write_leg(tmp_path, {"tests_run": 0}, measured_at_offset=100)
    assert li._zero_test_leg_record(tmp_path, "r1") == {"tests_run": 0}


def test_a_declared_targeted_set_is_unioned_with_the_touched_module_seeds(tmp_path):
    from coordinator_core.ops.dispatch_emit.tests.test_test_reach import _git, _write

    _git(tmp_path, "init", "-q")
    _write(tmp_path, "src/pkg/producer_runner.py", "")
    _write(tmp_path, "tests/test_producer_runner_fixture.py", "")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    params = {
        "targeted_test_paths": ["tests/test_declared.py"],
        "paths": ["src/pkg/producer_runner.py"], "repo_root": str(tmp_path),
    }

    nodes, searched = ltt.derived_nodes(params)

    assert nodes == ["tests/test_declared.py", "tests/test_producer_runner_fixture.py"]
    assert searched == ["src/pkg/producer_runner.py"]
    assert ltt.derived_nodes({"targeted_test_paths": ["tests/test_declared.py"]}) == (["tests/test_declared.py"], [])


_RUNNER_OK = "FSYNC = True\n\n\ndef write(path, text):\n    return FSYNC\n"
_RUNNER_BROKEN = "def write(path, text):\n    return None\n"
_CONSUMER_TEST = (
    "import sys\nfrom pathlib import Path\n\n"
    "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))\n\n"
    "from pkg import producer_runner\n\n\n"
    "def test_write_fsyncs():\n    assert producer_runner.write('p', 't') is True\n"
)


@pytest.mark.spawns_process
def test_a_change_breaking_a_pre_existing_consumer_layout_test_halts_the_landing_red(tmp_path, monkeypatch):
    import tempfile

    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
    from coordinator_core.ops.dispatch_emit import landing_reach
    from coordinator_core.ops.dispatch_emit.tests.test_test_reach import _git, _write

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    (tmp_path / "systemp").mkdir()
    root = tmp_path / "consumer"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _write(root, "src/pkg/__init__.py", "")
    _write(root, "src/pkg/producer_runner.py", _RUNNER_OK)
    _write(root, "tests/test_producer_runner_fixture.py", _CONSUMER_TEST)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()
    (root / "coordinator_core").mkdir()
    landing = ["src/pkg/producer_runner.py"]
    seeds = landing_reach.seeds_for_landing(root, landing)
    assert seeds == ["tests/test_producer_runner_fixture.py"]

    assert cov.verify(root, "run1", base, seeds, base_sha=base, touched=landing).verdict == "green"

    _write(root, landing[0], _RUNNER_BROKEN)
    _git(root, "commit", "-q", "-am", "break the runner")
    candidate = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()

    out = cov.verify(root, "run1", candidate, seeds, base_sha=base, touched=landing)

    assert out.verdict == "red", out
    assert any("tests/test_producer_runner_fixture.py" in n for n in out.failing), out
