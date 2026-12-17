"""A PARTIAL row whose outside-footprint gate-blocker names only node ids red at HEAD is credited, both landing paths."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import land_run, terminal_commit_ledger
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest

_NODE = "tests/test_sibling.py::test_x"
_PARTIAL = f"PARTIAL: C1\ngate-blocker: outside-footprint: {_NODE}\n"
_UNREVIEWED: dict = {}
_REVIEW_NOT_PASSED = {
    "prep": {"slice_files": ["a.py"]},
    "delivery": {"verdict": "FAIL"},
    "integration": {"unresolved": [], "confinement_violations": []},
}


def _request(tmp_path, report):
    (tmp_path / "report.md").write_text(report, encoding="utf-8")
    return CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=("a.py",), report="report.md"),))


def _manifest(tmp_path, ids):
    (tmp_path / ".baseline-reds.json").write_text(json.dumps({"test_ids": ids, "errors": []}), encoding="utf-8")


def _grade(tmp_path, report, review=_REVIEW_NOT_PASSED, held=frozenset()):
    return land_run._grade(
        tmp_path, _request(tmp_path, report), {"C1"}, review, None, None, set(held), None, None, None, None, {},
    )


def _regrade(tmp_path, report, review=_REVIEW_NOT_PASSED):
    return terminal_commit_ledger._regradable_chunks(tmp_path, _request(tmp_path, report), {"C1"}, review, {})


@pytest.mark.parametrize("call", [_grade, _regrade])
def test_a_blocker_red_at_head_credits_the_row(tmp_path, call):
    _manifest(tmp_path, [_NODE])
    assert call(tmp_path, _PARTIAL) == {"C1": f"pre-existing red: {_NODE}"}


@pytest.mark.parametrize("call", [_grade, _regrade])
def test_a_blocker_not_red_at_head_stays_incomplete(tmp_path, call):
    _manifest(tmp_path, ["tests/test_other.py::test_y"])
    assert call(tmp_path, _PARTIAL) == {}


@pytest.mark.parametrize("call", [_grade, _regrade])
def test_no_manifest_credits_nothing(tmp_path, call):
    assert call(tmp_path, _PARTIAL) == {}


@pytest.mark.parametrize("call", [_grade, _regrade])
def test_one_unred_id_among_several_credits_nothing(tmp_path, call):
    _manifest(tmp_path, [_NODE])
    report = f"PARTIAL: C1\ngate-blocker: outside-footprint: {_NODE} tests/test_z.py::test_z\n"
    assert call(tmp_path, report) == {}


@pytest.mark.parametrize("call", [_grade, _regrade])
def test_a_blocked_report_is_never_credited(tmp_path, call):
    _manifest(tmp_path, [_NODE])
    report = f"PARTIAL: C1\n<exit-status>BLOCKED</exit-status>\ngate-blocker: outside-footprint: {_NODE}\n"
    assert call(tmp_path, report) == {}


def test_a_held_row_is_not_credited_by_grade(tmp_path):
    _manifest(tmp_path, [_NODE])
    assert _grade(tmp_path, _PARTIAL, held={"C1"}) == {}


def test_a_blocker_with_no_node_id_is_never_credited(tmp_path):
    _manifest(tmp_path, [_NODE])
    assert _grade(tmp_path, "PARTIAL: C1\ngate-blocker: outside-footprint: src/sibling.ts error TS2304\n") == {}


def test_a_passed_review_still_credits_by_slice_files(tmp_path):
    review = {**_REVIEW_NOT_PASSED, "delivery": {"verdict": "PASS"}}
    assert _grade(tmp_path, _PARTIAL, review=review)["C1"].startswith("outside-footprint")
    assert _regrade(tmp_path, _PARTIAL, review=review)["C1"].startswith("outside-footprint")


def test_a_passed_review_over_other_files_does_not_fall_through_to_the_red_rule_in_regrade(tmp_path):
    _manifest(tmp_path, [_NODE])
    review = {**_REVIEW_NOT_PASSED, "delivery": {"verdict": "PASS"}, "prep": {"slice_files": ["other.py"]}}
    assert _regrade(tmp_path, _PARTIAL, review=review) == {}


def test_regrade_uses_the_run_verdict_when_a_run_id_is_given(tmp_path):
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify

    path = clean_overlay_verify.verdict_path(tmp_path, "run-1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"verdict": "pre_existing", "failing_ids": [_NODE]}), encoding="utf-8")
    out = terminal_commit_ledger._regradable_chunks(
        tmp_path, _request(tmp_path, _PARTIAL), {"C1"}, _REVIEW_NOT_PASSED, {}, run_id="run-1",
    )
    assert out == {"C1": f"pre-existing red: {_NODE}"}
