"""execute_review's prep guard: a records-only reply that names changed declared files is a partial delivery, never no-op."""

import json

from coordinator_core.ops.review_mint import execute_review
from coordinator_core.ops.review_mint.tests.test_execute_review import _run_prep_block_with_replies

PATH = "docs/wiki/new.md"
_RECORDS_ONLY = {
    "slices": [], "verdict": None, "error": None, "foreign_claims": [], "basis": "worktree",
    "whole_diff_path": None, "product_files": 0, "review_skip": {"kind": "records-only", "paths": [PATH]},
}


def test_a_counted_product_file_proceeds_verify_only_with_no_halt():
    result = _run_prep_block_with_replies([{**_RECORDS_ONLY, "product_files": 1, "changed_declared": [PATH]}])
    assert "halted" not in result and "error" not in result
    assert result["verifyOnly"] is True
    assert result["calls"] <= 2


def test_a_changed_declared_file_with_a_zero_count_halts_partial_delivery_and_names_it():
    result = _run_prep_block_with_replies([{**_RECORDS_ONLY, "changed_declared": [PATH, "state/x/y.md"]}])
    assert result["halted"] == "partial-delivery"
    assert PATH in result["reason"] and "state/x/y.md" in result["reason"]
    assert result["reason"].startswith("partial delivery: declared files changed on disk and not landed: ")
    assert result["files"] == [PATH, "state/x/y.md"]
    assert "no-op" not in json.dumps(result)


def test_an_absent_or_empty_changed_declared_still_halts_no_op():
    for extra in ({}, {"changed_declared": []}):
        result = _run_prep_block_with_replies([{**_RECORDS_ONLY, **extra}])
        assert result["halted"] == "no-op"
        assert result["reason"] == "the run changed no product file; nothing to review or commit"
        assert "files" not in result


def test_a_non_array_changed_declared_does_not_override_the_no_op_halt():
    result = _run_prep_block_with_replies([{**_RECORDS_ONLY, "changed_declared": PATH}])
    assert result["halted"] == "no-op"


def test_the_prep_reply_schema_keeps_changed_declared_and_the_no_op_text_stays_once_for_the_single_exit_rewrite():
    schema = json.loads(execute_review._with_changed_declared('{"type": "object", "required": ["a"]}'))
    assert schema["properties"]["changed_declared"]["type"] == "array"
    assert schema["required"] == ["a"]
    assert execute_review._PREP_GUARDS_JS.count("return { halted: 'no-op',") == 1
