"""A review scaffold nobody filled in owes no finding; one with text under Findings does."""
from coordinator_core.ops.dispatch_emit.terminal_commit_review import _sidecar_owes_nothing

BLANK = "# Review\n\n## Findings\n\n<!-- one entry per finding:\nseverity, file -->\n\n## Verdict\n"


def test_a_hint_comment_under_findings_is_no_finding():
    assert _sidecar_owes_nothing(BLANK, None) is True


def test_text_under_findings_still_owes():
    assert _sidecar_owes_nothing(BLANK.replace("## Verdict", "- P1 wrong sign\n\n## Verdict"), None) is False
