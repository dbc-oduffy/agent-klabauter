"""An incomplete prep reply over counted product files falls back to one whole-diff slice, never the no-slices halt."""

import json

import pytest

from coordinator_core.ops.review_mint.execute_review import NO_SLICES_HALT
from coordinator_core.ops.review_mint.tests.test_execute_review import _FULL, _run_in_wave

_ROWS = 4
_INCOMPLETE = {
    "slices": [],
    "verdict": None,
    "error": None,
    "foreign_claims": [],
    "product_files": 3,
    "whole_diff_path": "d/run.diff",
}


def _patch(reply: dict) -> str:
    return "(r, n) => ({ prep: { ..." + json.dumps(reply) + ", seq: n }, review: { v: 'x' } })"


def test_incomplete_reply_over_product_files_gets_exactly_one_whole_diff_slice():
    result = _run_in_wave(_FULL, _ROWS, patch=_patch(_INCOMPLETE))
    assert "error" not in result
    assert not str(result.get("halted", "")).startswith(NO_SLICES_HALT)
    [slice_] = result["prep"]["slices"]
    assert slice_["id"] == "whole-diff"
    assert slice_["diff_path"] == "d/run.diff"
    assert slice_["sidecar_path"] == "d/run.whole-slice.md"


@pytest.mark.parametrize(
    "reply,cause",
    [
        ({**_INCOMPLETE, "verdict": "PARTITION-MANDATORY"}, "prep verdict: PARTITION-MANDATORY"),
        ({**_INCOMPLETE, "error": "freeze failed"}, "prep error: freeze failed"),
        ({**_INCOMPLETE, "foreign_claims": [{"path": "p.py"}]}, "prep reply incomplete: no verdict or error"),
    ],
)
def test_a_verdict_error_or_peer_claim_still_halts(reply, cause):
    result = _run_in_wave(_FULL, _ROWS, patch=_patch(reply))
    assert result["halted"].startswith(NO_SLICES_HALT + " (" + cause)


def test_zero_product_files_does_not_synthesise_a_slice():
    result = _run_in_wave(_FULL, _ROWS, landed={"C1": {"status": "coded"}}, patch=_patch({**_INCOMPLETE, "product_files": 0}))
    assert str(result["halted"]).startswith(NO_SLICES_HALT)
