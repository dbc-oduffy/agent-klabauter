"""validation.ran takes its test counts from the run's final test-leg verdict, never a superseded attempt."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import run_close
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path

RUN_ID = "ask-20261208T000000-abcdef"


def _write_verdict(root: Path, record: dict) -> None:
    path = measured_rev_record_path(root, RUN_ID).parent / "test-leg.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


def _block(review_detail: str) -> dict:
    return {
        "run_id": RUN_ID,
        "legs": {
            "review": {"status": "ran", "detail": review_detail},
            "lessons": {"status": "ran", "detail": "lessons filed"},
        },
    }


def test_final_zero_failure_verdict_replaces_superseded_failed_attempt(tmp_path: Path) -> None:
    _write_verdict(tmp_path, {"status_after": "pass", "tests_run": 167, "tests_failed": 0, "failing": []})
    val = run_close.with_validation(_block("tests 167 / 1 failed"), None, tmp_path)["validation"]
    assert val["ran"][0] == "tests: 167 run / 0 failed (final verdict: test-leg.json)"
    assert not any("1 failed" in item for item in val["ran"])
    assert any(item.startswith("lessons") for item in val["ran"])


def test_final_failing_verdict_is_reported_failing(tmp_path: Path) -> None:
    _write_verdict(tmp_path, {"status": "fail", "tests_run": 10, "failing": ["a::t1", "a::t2"]})
    val = run_close.with_validation(_block("tests 10 / 0 failed"), None, tmp_path)["validation"]
    assert val["ran"][0] == "tests: 10 run / 2 failed (final verdict: test-leg.json)"
    assert not any("0 failed" in item for item in val["ran"])


def test_explicit_test_run_id_overrides_the_block_key(tmp_path: Path) -> None:
    _write_verdict(tmp_path, {"status": "pass", "tests_run": 5, "tests_failed": 0})
    block = _block("")
    block["run_id"] = "some-close-key"
    val = run_close.with_validation(block, None, tmp_path, test_run_id=RUN_ID)["validation"]
    assert val["ran"][0].startswith("tests: 5 run / 0 failed")


def test_no_verdict_record_leaves_leg_lines_untouched(tmp_path: Path) -> None:
    val = run_close.with_validation(_block("tests 167 / 1 failed"), None, tmp_path)["validation"]
    assert any("1 failed" in item for item in val["ran"])
    assert not any(item.startswith("tests:") for item in val["ran"])


def test_zero_count_verdict_never_replaces_leg_lines(tmp_path: Path) -> None:
    _write_verdict(tmp_path, {"status": "pass", "tests_run": 0, "tests_failed": 0})
    val = run_close.with_validation(_block("tests 167 / 1 failed"), None, tmp_path)["validation"]
    assert any("1 failed" in item for item in val["ran"])


def test_no_root_leaves_validation_as_before() -> None:
    val = run_close.with_validation(_block("tests 167 / 1 failed"), None)["validation"]
    assert not any(item.startswith("tests:") for item in val["ran"])
