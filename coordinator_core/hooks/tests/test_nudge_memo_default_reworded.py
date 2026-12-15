"""Pins the live-owner-first cross-repo route in the handoff nudge."""
from __future__ import annotations

from coordinator_core.hooks import nudge_unauthorized_handoff as handoff


def test_handoff_nudge_template_names_sendmessage_then_memo():
    assert "SendMessage the live owner; none live -> cross-repo-memo" in handoff._NUDGE_MSG_TEMPLATE
