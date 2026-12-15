"""The drain reads the run a released resume minted, `ask-` or `warp-` shaped, out of the submit hook's reason."""
from __future__ import annotations

from coordinator_core.ask_spool import drain

SUCCESSOR = "warp-2026-12-15-brief-read-pointer-own-line-3db7b8-20261215T055454-3cc3b2"
REASON = (
    f"Submitted to the engine as run {SUCCESSOR}. Carries revisions: "
    "warp-2026-12-15-brief-read-pointer-own-line-3db7b8-20261215T035415-8d194b:N1 (EM note)."
)


def test_a_warp_successor_named_in_the_reason_is_found_first():
    assert drain._ASK_RUN.search(REASON).group(0) == SUCCESSOR


def test_an_ask_run_still_matches():
    assert drain._ASK_RUN.search("Submitted to the engine as run ask-20261215T060242-bfbcd5.").group(0) == (
        "ask-20261215T060242-bfbcd5"
    )


def test_a_bare_stamp_without_a_run_prefix_does_not_match():
    assert drain._ASK_RUN.search("spooled at 20261215T055454-3cc3b2") is None
