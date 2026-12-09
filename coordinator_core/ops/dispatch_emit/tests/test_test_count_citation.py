"""cited_count_gate: an uncited, mis-hashed, disagreeing or timed-out test count is refused."""

from __future__ import annotations

import hashlib
import json

from coordinator_core.ops.dispatch_emit import test_count_citation as tcc
from coordinator_core.ops.dispatch_emit.test_count_citation import (
    CAUSE_EMPTY_ARGV,
    CAUSE_OWN_DELTA_MISSING,
    CAUSE_ZERO_TESTS,
    STALE_DETAIL,
    TEST_COUNT_REFUSED,
    cited_count_gate,
)


def _write(root, rel, record):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cite(rel, digest):
    return f"[verdict: {rel} sha256:{digest}]"


OVERLAY = "state/warp/r1/overlay-verdict.json"


def test_constants():
    assert (CAUSE_OWN_DELTA_MISSING, CAUSE_ZERO_TESTS, CAUSE_EMPTY_ARGV, STALE_DETAIL, TEST_COUNT_REFUSED) == (
        "own_delta_missing", "zero_tests", "empty_argv", "stale", "test-count-uncited")


def test_text_without_counts_is_not_gated(tmp_path):
    assert cited_count_gate(tmp_path, "Shipped the module; nothing measured.") == (None, {})
    assert cited_count_gate(tmp_path, "") == (None, {})


def test_uncited_count_refused(tmp_path):
    refusal, reply = cited_count_gate(tmp_path, "Tests: 245 passed / 1 failed")
    assert refusal and refusal.startswith(TEST_COUNT_REFUSED)
    assert reply["uncited"] == ["Tests: 245 passed / 1 failed"]


def test_cited_matching_counts_accepted(tmp_path):
    digest = _write(tmp_path, OVERLAY, {"verdict": "red", "summaries": ["a: 1 failed, 244 passed in 3s"]})
    note = f"Result: 244 passed, 1 failed {_cite(OVERLAY, digest)}"
    refusal, reply = cited_count_gate(tmp_path, note)
    assert refusal is None and reply["checked"] == 1


def test_detail_summary_line_is_a_count_source(tmp_path):
    digest = _write(tmp_path, OVERLAY, {"verdict": "green", "detail": "...\n==== 12 passed in 1.2s ====\n"})
    assert cited_count_gate(tmp_path, f"12 passed {_cite(OVERLAY, digest)}")[0] is None


def test_hash_mismatch_refused(tmp_path):
    _write(tmp_path, OVERLAY, {"verdict": "green", "detail": "5 passed in 1s"})
    refusal, reply = cited_count_gate(tmp_path, f"5 passed {_cite(OVERLAY, 'a' * 64)}")
    assert refusal and "does not hash" in refusal
    assert reply["mismatched"]


def test_counts_disagreeing_with_file_refused(tmp_path):
    digest = _write(tmp_path, OVERLAY, {"verdict": "green", "detail": "5 passed in 1s"})
    refusal, _ = cited_count_gate(tmp_path, f"6 passed {_cite(OVERLAY, digest)}")
    assert refusal and "does not carry those counts" in refusal
    assert cited_count_gate(tmp_path, f"5 passed, 1 failed {_cite(OVERLAY, digest)}")[0]


def test_parallel_invocations_match_total_or_single(tmp_path):
    digest = _write(tmp_path, OVERLAY, {"verdict": "red", "summaries": ["seeds: 1 failed, 9 passed in 1s", "shard: 20 passed in 2s"]})
    cite = _cite(OVERLAY, digest)
    assert cited_count_gate(tmp_path, f"29 passed, 1 failed {cite}")[0] is None
    assert cited_count_gate(tmp_path, f"20 passed {cite}")[0] is None
    assert cited_count_gate(tmp_path, f"30 passed {cite}")[0]


def test_test_leg_receipt_is_a_citation_target(tmp_path):
    rel = "state/warp/r1/test-leg.json"
    digest = _write(tmp_path, rel, {"status": "pass", "tests_run": 334, "tests_failed": 0})
    assert cited_count_gate(tmp_path, f"334 passed, 0 failed {_cite(rel, digest)}")[0] is None
    assert cited_count_gate(tmp_path, f"333 passed {_cite(rel, digest)}")[0]


def test_timed_out_verdict_refused_as_a_tally_accepted_when_reported(tmp_path):
    digest = _write(tmp_path, OVERLAY, {
        "verdict": "inconclusive", "timed_out": True, "summaries": ["seeds: 3 failed, 40 passed in 9s"]})
    cite = _cite(OVERLAY, digest)
    refusal, reply = cited_count_gate(tmp_path, f"40 passed, 3 failed {cite}")
    assert refusal and reply["timed_out"]
    assert cited_count_gate(tmp_path, f"Overlay timed out with partial counts 40 passed, 3 failed {cite}")[0] is None
    assert cited_count_gate(tmp_path, f"Overlay timed out, 99 passed {cite}")[0]


def test_timed_out_without_partial_counts_cannot_back_a_count(tmp_path):
    digest = _write(tmp_path, OVERLAY, {"verdict": "inconclusive", "timed_out": True, "detail": "no output"})
    assert cited_count_gate(tmp_path, f"timed out, 4 passed {_cite(OVERLAY, digest)}")[0]


def test_uncounted_causes_and_stale_cannot_be_cited(tmp_path):
    for cause in (CAUSE_ZERO_TESTS, CAUSE_EMPTY_ARGV, CAUSE_OWN_DELTA_MISSING):
        digest = _write(tmp_path, OVERLAY, {"verdict": "inconclusive", "zero_run_cause": cause, "detail": "1 passed in 1s"})
        refusal, _ = cited_count_gate(tmp_path, f"1 passed {_cite(OVERLAY, digest)}")
        assert refusal and "uncounted verdict" in refusal
    digest = _write(tmp_path, OVERLAY, {"verdict": "mismatch", "detail": STALE_DETAIL})
    assert cited_count_gate(tmp_path, f"1 passed {_cite(OVERLAY, digest)}")[0]


def test_unsafe_and_missing_paths_refused(tmp_path):
    for rel in ("../outside.json", "/abs/overlay-verdict.json", "state/none.json"):
        assert cited_count_gate(tmp_path, f"1 passed {_cite(rel, 'b' * 64)}")[0]


def test_citation_elsewhere_in_text_backs_a_line(tmp_path):
    digest = _write(tmp_path, OVERLAY, {"verdict": "green", "detail": "7 passed in 1s"})
    note = f"Evidence {_cite(OVERLAY, digest)}\n\nValidation: 7 passed"
    assert cited_count_gate(tmp_path, note)[0] is None


def test_error_singular_and_plural_normalize(tmp_path):
    digest = _write(tmp_path, OVERLAY, {"verdict": "red", "detail": "1 error, 2 passed in 1s"})
    assert cited_count_gate(tmp_path, f"2 passed, 1 errors {_cite(OVERLAY, digest)}")[0] is None


def test_module_is_pure():
    assert "subprocess" not in vars(tcc)
