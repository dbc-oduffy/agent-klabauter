"""A run whose own inline test leg ran green is stamped from that run, so the ledger freshness check does not report `tests_ran_at absent`.

Shape of run 409376: `inline_review.tests` is `fail` only because the clean overlay was inconclusive, while its
`test_leg` block holds the green 337-test run; no `test-leg.json` exists.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_ledger_tests_ran_at_from_inline_tests.py -q
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ledger_test_freshness import stale_tests_refusal

EDIT = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
RAN = EDIT + timedelta(minutes=10)


def _touch(path: Path, when: datetime) -> None:
    os.utime(path, (when.timestamp(), when.timestamp()))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    _touch(tmp_path / "a.py", EDIT)
    return tmp_path


def _inline(tmp_path: Path, when: datetime | None = RAN, **tests: object) -> dict:
    sidecar = tmp_path / "runner.md"
    sidecar.write_text("report\n", encoding="utf-8")
    if when is not None:
        _touch(sidecar, when)
    body = {
        "status": "fail", "run": 337, "failed": 0,
        "sidecar": sidecar.as_posix(),
        "overlay": {"exit_code": 2, "detail": "clean-overlay verdict inconclusive (exit 2)"},
        "test_leg": {"status": "pass", "run": 337, "failed": 0},
    }
    body.update(tests)
    return {"tests": body}


def _refusal(repo: Path, inline_review: dict | None) -> str | None:
    return stale_tests_refusal(repo, ["a.py"], {}, None, inline_review)


def test_the_baseline_with_no_run_stamp_is_absent(repo: Path) -> None:
    assert "tests_ran_at absent" in (_refusal(repo, None) or "")


def test_a_green_inline_leg_behind_an_inconclusive_overlay_stamps_the_run(repo: Path) -> None:
    assert _refusal(repo, _inline(repo)) is None


def test_a_stamp_recorded_on_the_leg_block_is_read_before_the_sidecar(repo: Path) -> None:
    review = _inline(repo, when=None)
    review["tests"]["test_leg"]["measured_at"] = RAN.isoformat()
    assert _refusal(repo, review) is None


def test_a_green_inline_leg_older_than_the_last_edit_is_still_stale(repo: Path) -> None:
    reason = _refusal(repo, _inline(repo, when=EDIT - timedelta(minutes=5)))
    assert reason is not None and "test" in reason


@pytest.mark.parametrize("tests", [
    {"test_leg": {"status": "fail", "run": 337, "failed": 2}},
    {"test_leg": {"status": "pass", "run": 0, "failed": 0}},
    {"test_leg": {"status": "pass", "run": 337, "failed": 1}},
    {"overlay": {"exit_code": 1, "detail": "clean-overlay verdict red: x"}},
    {"timeout": {"cause": "deadline"}},
    {"sidecar": None},
])
def test_a_run_with_no_green_test_run_still_reports_absent(repo: Path, tests: dict) -> None:
    review = _inline(repo, **tests)
    if tests == {"sidecar": None}:
        review["tests"].pop("sidecar")
    assert "tests_ran_at absent" in (_refusal(repo, review) or "")


def test_a_non_pass_leg_with_no_leg_block_stays_absent(repo: Path) -> None:
    review = {"tests": {"status": "fail", "tests_run": 5, "tests_failed": 1}}
    assert "tests_ran_at absent" in (_refusal(repo, review) or "")


def test_a_green_tests_block_with_no_leg_block_is_read(repo: Path) -> None:
    review = _inline(repo, status="pass", tests_run=12, tests_failed=0)
    review["tests"].pop("test_leg")
    review["tests"].pop("overlay")
    assert _refusal(repo, review) is None
