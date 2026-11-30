"""A receipt must be stamped with the reviewer's TYPE, never a dispatch label.

`_is_close_receipt_reviewer` reads `agent_type` AND `subagent_type`, because
which one carries the persona is not fixed across callers. The stamp beneath
it read only `agent_type`.
For a NAMED (Agent-teams teammate) dispatch that field holds the teammate's
own name rather than a `coordinator:*` type — the same one-leg/two-leg
asymmetry `block_reviewer_bash_outside_allowlist`'s Divergence 16 fixed in
its `effective_type` selection.

The result was a receipt no reader could ever credit:
`receipt_credit._counting_receipt_stamps` requires the stamped type's bare
form to be a `DELEGATE_REVIEWERS` member, and a teammate name is not one. Of
2899 sidecars measured 2026-08-28 exactly one failed a receipt condition, and
this was it — a real `coordinator:staff-eng` plan review dispatched as
`the Staff Engineer-gate`, silently dropped from coverage.

Negative spec these tests also pin: the fix NEVER widens the vocabulary.
Admitting `the Staff Engineer-gate` would ratify the mislabel and grow a closed set by one
for every label anyone picks.
"""

from __future__ import annotations

import pytest

from coordinator_core.reviewer_vocabulary import CLOSE_RECEIPT_REVIEWERS, DELEGATE_REVIEWERS
from coordinator_core.subagent_sandbox.provision_report import (
    _is_close_receipt_reviewer,
    _receipt_agent_type,
)


def test_a_named_dispatch_stamps_the_type_not_the_label():
    agent_type, subagent_type = "patrik-gate", "coordinator:staff-eng"

    assert _is_close_receipt_reviewer(agent_type, subagent_type), (
        "eligibility already resolved this correctly — only the stamp was wrong"
    )
    assert (
        _receipt_agent_type(agent_type, subagent_type, DELEGATE_REVIEWERS)
        == "coordinator:staff-eng"
    )


def test_the_stamped_type_is_creditable_by_the_reader():
    stamped = _receipt_agent_type("patrik-gate", "coordinator:staff-eng", DELEGATE_REVIEWERS)

    bare = stamped.rpartition(":")[2] if ":" in stamped else stamped
    assert bare in DELEGATE_REVIEWERS

    dropped = "patrik-gate"
    assert dropped not in DELEGATE_REVIEWERS, (
        "the label must stay OUT of the vocabulary — admitting it would ratify "
        "the mislabel instead of fixing it"
    )


@pytest.mark.parametrize(
    "agent_type, subagent_type, expected",
    [
        ("coordinator:code-reviewer", "", "coordinator:code-reviewer"),
        ("coordinator:code-reviewer", "coordinator:staff-eng", "coordinator:code-reviewer"),
        ("archive-guard", "coordinator:code-reviewer", "coordinator:code-reviewer"),
        ("", "coordinator:staff-eng", "coordinator:staff-eng"),
    ],
)
def test_prefers_agent_type_when_both_resolve(agent_type, subagent_type, expected):
    assert _receipt_agent_type(agent_type, subagent_type, DELEGATE_REVIEWERS) == expected


def test_never_invents_a_type_when_neither_label_resolves():
    assert _receipt_agent_type("odd-name", "also-odd", DELEGATE_REVIEWERS) == "odd-name"
    assert _receipt_agent_type("", "", DELEGATE_REVIEWERS) == ""


def test_close_floor_reviewer_resolves_and_stamps_a_receipt():
    """C2: the close-floor's own mandatory reviewer (`overengineering-reviewer`)
    is a `CLOSE_RECEIPT_REVIEWERS` member but NOT a `DELEGATE_REVIEWERS` one —
    eligibility must be checked against the wider set, or Kira's sidecar never
    gets a `review_receipt:` block at all."""
    agent_type, subagent_type = "coordinator:overengineering-reviewer", ""

    assert "overengineering-reviewer" not in DELEGATE_REVIEWERS, (
        "the close-floor reviewer must stay OUT of the delegate set — this "
        "test would be vacuous if it were already a member"
    )
    assert _is_close_receipt_reviewer(agent_type, subagent_type)
    assert (
        _receipt_agent_type(agent_type, subagent_type, CLOSE_RECEIPT_REVIEWERS)
        == "coordinator:overengineering-reviewer"
    )


def test_ue_domain_reviewer_resolves_and_stamps_a_receipt_without_commit_credit():
    agent_type, subagent_type = "game-dev:staff-game-dev", ""

    assert "staff-game-dev" not in DELEGATE_REVIEWERS
    assert _is_close_receipt_reviewer(agent_type, subagent_type)
    assert (
        _receipt_agent_type(agent_type, subagent_type, CLOSE_RECEIPT_REVIEWERS)
        == "game-dev:staff-game-dev"
    )


def test_a_non_reviewer_teammate_name_stamps_nothing():
    agent_type, subagent_type = "archive-guard", ""

    assert not _is_close_receipt_reviewer(agent_type, subagent_type)
