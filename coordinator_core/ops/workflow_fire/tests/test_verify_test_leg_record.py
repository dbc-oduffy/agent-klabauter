"""The host Verify-tests record names failing node ids with messages and states the measured-vs-head rev gap."""

import json

from coordinator_core.ops.workflow_fire import headless

MEASURED = "a" * 40


def _run(tmp_path, monkeypatch, measured, *, head=MEASURED, pinned=None, exit_code=1):
    run_dir = tmp_path / "state/warp/r1"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps({"test_targets": ["tests/test_a.py"]}), encoding="utf-8")

    def fake(repo, output, artifacts, targets, base, timeout, baseline_output=None, **_pin):
        output.write_text(json.dumps(measured), encoding="utf-8")
        return exit_code, dict(measured)

    monkeypatch.setattr(headless, "_run_pinned_test_leg", fake)
    monkeypatch.setattr(headless, "_record_measured_rev", lambda *_a, **_k: (pinned, None))
    from coordinator_core.git import git_state

    monkeypatch.setattr(git_state, "head_sha", lambda *_a, **_k: head)
    params = {"targets": ["tests/test_a.py"], "out_path": "state/warp/r1/test-leg.json"}
    result = headless._verify_test_leg(params, str(tmp_path), tmp_path / "art", 60, run_id="r1")
    return result, json.loads((run_dir / "test-leg.json").read_text(encoding="utf-8"))


def test_failed_leg_record_names_failing_ids_messages_and_persists_them(tmp_path, monkeypatch):
    measured = {"status": "fail", "tests_run": 3, "tests_failed": 1,
                "failing": ["tests/test_a.py::test_red"],
                "failing_detail": [{"node_id": "tests/test_a.py::test_red", "message": "AssertionError: boom"}]}
    result, saved = _run(tmp_path, monkeypatch, measured)
    for record in (result, saved):
        assert record["failing"] == ["tests/test_a.py::test_red"]
        assert record["failing_detail"] == [
            {"node_id": "tests/test_a.py::test_red", "message": "AssertionError: boom"}]


def test_failed_leg_without_recovered_ids_says_so_instead_of_counts_only(tmp_path, monkeypatch):
    measured = {"status": "fail", "tests_run": 203, "tests_failed": 102}
    result, saved = _run(tmp_path, monkeypatch, measured)
    for record in (result, saved):
        assert record["failing"] == []
        assert "no failing node id was recovered" in record["failing_detail"][0]["message"]


def test_passing_leg_carries_no_failure_fields(tmp_path, monkeypatch):
    result, _saved = _run(tmp_path, monkeypatch, {"status": "pass", "tests_run": 2, "tests_failed": 0})
    assert "failing" not in result and "failing_detail" not in result


def test_record_states_measured_rev_head_rev_and_the_gap_reason(tmp_path, monkeypatch):
    measured = {"status": "fail", "tests_run": 1, "tests_failed": 1, "own_tree": {"at": MEASURED, "overlaid": []}}
    result, saved = _run(tmp_path, monkeypatch, measured, head="b" * 40)
    for record in (result, saved):
        assert record["measured_rev"] == MEASURED and record["head_rev"] == "b" * 40
        assert MEASURED[:12] in record["rev_gap_reason"] and "HEAD" in record["rev_gap_reason"]


def test_record_with_equal_revs_states_no_gap(tmp_path, monkeypatch):
    measured = {"status": "pass", "tests_run": 1, "tests_failed": 0, "own_tree": {"at": MEASURED, "overlaid": []}}
    result, _saved = _run(tmp_path, monkeypatch, measured)
    assert result["rev_gap_reason"].startswith("none")


def test_record_with_pinned_candidate_sha_states_it_is_not_head(tmp_path, monkeypatch):
    measured = {"status": "fail", "tests_run": 1, "tests_failed": 1, "own_tree": {"at": MEASURED, "overlaid": []}}
    result, saved = _run(tmp_path, monkeypatch, measured, head="b" * 40, pinned=MEASURED)
    for record in (result, saved):
        assert record["measured_rev"] == MEASURED and record["head_rev"] == "b" * 40
        assert "pinned candidate revision" in record["rev_gap_reason"]


def test_pinned_leg_that_did_not_verify_the_candidate_is_an_error(tmp_path, monkeypatch):
    measured = {"status": "pass", "tests_run": 1, "tests_failed": 0, "own_tree": {"at": "c" * 40, "overlaid": []}}
    result, _saved = _run(tmp_path, monkeypatch, measured, pinned=MEASURED)
    assert result["status"] == "error"


def test_verify_clears_failing_when_all_failing_are_pre_existing(tmp_path, monkeypatch):
    measured = {
        "status": "fail",
        "status_after": "fail",
        "tests_run": 36,
        "tests_failed": 1,
        "failing": ["tests/test_a.py::test_pre"],
        "failing_detail": [{"node_id": "tests/test_a.py::test_pre", "message": "pre-existing"}],
        "pre_existing": ["tests/test_a.py::test_pre"],
    }
    result, saved = _run(tmp_path, monkeypatch, measured, exit_code=0)
    assert result["status"] == "pass"
    assert result["tests_failed"] == 0
    assert "failing" not in result and "failing_detail" not in result
    assert saved["status"] == "pass" and saved["status_after"] == "pass"
    assert saved["tests_failed"] == 0
    assert saved["failing"] == [] and saved["failing_detail"] == []
    assert saved["pre_existing"] == ["tests/test_a.py::test_pre"]


def test_reply_carries_reask_for_this_run_red_only(tmp_path, monkeypatch):
    measured = {
        "status": "fail", "tests_run": 5, "tests_failed": 2,
        "failing": ["tests/test_a.py::test_pre", "tests/test_a.py::test_new"],
        "failing_detail": [{"node_id": "tests/test_a.py::test_new", "message": "AssertionError: new"}],
        "pre_existing": ["tests/test_a.py::test_pre"],
    }
    result, _saved = _run(tmp_path, monkeypatch, measured, exit_code=0)
    assert result["reask"]["nodes"] == ["tests/test_a.py::test_new"]
    assert result["reask"]["detail"][0]["message"] == "AssertionError: new"


def test_reply_carries_no_reask_when_all_failing_are_pre_existing(tmp_path, monkeypatch):
    measured = {"status": "fail", "tests_run": 5, "tests_failed": 1, "failing": ["tests/test_a.py::test_pre"],
                "pre_existing": ["tests/test_a.py::test_pre"]}
    result, _saved = _run(tmp_path, monkeypatch, measured, exit_code=0)
    assert "reask" not in result
    result, _saved = _run(tmp_path, monkeypatch, {"status": "pass", "tests_run": 2, "tests_failed": 0}, exit_code=0)
    assert "reask" not in result


def test_verify_retains_failing_when_new_red_accompanies_pre_existing(tmp_path, monkeypatch):
    measured = {
        "status": "fail",
        "status_after": "fail",
        "tests_run": 36,
        "tests_failed": 2,
        "failing": ["tests/test_a.py::test_pre", "tests/test_a.py::test_new"],
        "failing_detail": [
            {"node_id": "tests/test_a.py::test_pre", "message": "pre-existing"},
            {"node_id": "tests/test_a.py::test_new", "message": "new red"},
        ],
        "pre_existing": ["tests/test_a.py::test_pre"],
    }
    result, saved = _run(tmp_path, monkeypatch, measured, exit_code=0)
    assert result["status"] == "fail"
    assert result["tests_failed"] == 2
    assert result["failing"] == ["tests/test_a.py::test_pre", "tests/test_a.py::test_new"]
    assert saved["status"] == "fail" and saved["tests_failed"] == 2

