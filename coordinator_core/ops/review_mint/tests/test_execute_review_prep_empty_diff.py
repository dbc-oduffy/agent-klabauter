"""execute_review's prep guard: prep's own empty-diff review_skip proceeds verify-only, never the no-slices halt."""

import json

from coordinator_core.ops.review_mint.execute_review import NO_SLICES_HALT, NOTHING_NEW_VERDICT
from coordinator_core.ops.review_mint.tests.test_execute_review import (
    _FULL,
    _run_in_wave,
    _run_prep_block_with_replies,
)
from coordinator_core.ops.review_prep import EMPTY_DIFF_VERDICT

_EMPTY_DIFF_REPLY = {
    "slices": [], "verdict": EMPTY_DIFF_VERDICT, "error": None, "foreign_claims": [], "product_files": 0,
    "review_skip": {"kind": EMPTY_DIFF_VERDICT, "paths": ["a.py", "b.py"]},
}
_INCOMPLETE = {"slices": [], "verdict": None, "error": None, "foreign_claims": [], "product_files": None}


def test_empty_diff_reply_proceeds_verify_only_without_the_no_slices_halt():
    result = _run_prep_block_with_replies([_EMPTY_DIFF_REPLY])
    assert "error" not in result
    assert not str(result.get("halted", "")).startswith(NO_SLICES_HALT)
    assert result["verifyOnly"] is True
    assert result["calls"] == 1


def test_empty_diff_reply_over_landed_product_paths_is_verify_only_and_keeps_its_own_verdict():
    landed = {"C1": {"paths": ["a.py"], "declared": ["a.py"]}}
    patch = "(r, n) => ({ prep: { ..." + json.dumps(_EMPTY_DIFF_REPLY) + ", seq: n }, review: { v: 'x' } })"
    result = _run_in_wave(_FULL, 4, landed=landed, patch=patch)
    assert "error" not in result
    assert not str(result.get("halted", "")).startswith(NO_SLICES_HALT)
    assert result["verifyOnly"] is True
    assert result["prep"]["verdict"] == EMPTY_DIFF_VERDICT != NOTHING_NEW_VERDICT


def test_incomplete_reply_without_a_review_skip_still_halts_after_one_retry():
    result = _run_prep_block_with_replies([_INCOMPLETE])
    assert str(result["halted"]).startswith(NO_SLICES_HALT)
    assert result["halted"].endswith(" after 1 retry)")


def test_a_review_skip_of_another_kind_does_not_qualify_as_empty_diff():
    reply = {**_EMPTY_DIFF_REPLY, "verdict": None, "review_skip": {"kind": "something-else"}}
    result = _run_prep_block_with_replies([reply])
    assert str(result["halted"]).startswith(NO_SLICES_HALT)
