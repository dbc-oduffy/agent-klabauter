"""Pins that flag-not-abort wording is not an authority-laundering rewrite while a genuine relaxation still is."""

from __future__ import annotations

from coordinator_core.rulings import citations as c

RULING = (
    "R1",
    "The clean-room bar for vendor code copied into Main is a hard standing ruling: vendor code copied into Main needs the clean-room review.",
)
SCOPE = "the clean-room review for vendor code copied into Main"


def _kinds(text):
    return [d.kind for d in c.detect_authority_and_k_rewrites(text, [RULING])]


def test_flag_never_abort_wording_is_not_flagged():
    for text in (
        f"The check on {SCOPE} is a non-blocking flag.\n",
        f"The check on {SCOPE} flags and never aborts the run.\n",
        f"The check on {SCOPE} flags rather than aborts; a non-blocking flag.\n",
        f"Rule 7: {SCOPE} is flagged, not aborted; a non-blocking flag.\n",
    ):
        assert _kinds(text) == [], text


def test_genuine_relaxation_is_still_flagged():
    for text in (
        f"{SCOPE} is not a blocker.\n",
        f"The check on {SCOPE} flags and never aborts, but {SCOPE} is not a blocker.\n",
        f"{SCOPE} is non-blocking.\n",
    ):
        assert _kinds(text) == [c.KIND_AUTHORITY_LAUNDERING], text
