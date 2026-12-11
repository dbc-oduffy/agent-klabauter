"""The cd-prefix guard's rewrite is emitted only when it re-tokenizes to the original."""
from __future__ import annotations

import shlex

from coordinator_core.bash_guards import guard_offer_git_c as g
from coordinator_core.guard_messages.alternative_record import ReadyCommand
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path
import pytest


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

MSG = 'feat: x\n\nbody with && and ; and "quotes"\n\nmore'


def test_round_trip_accepts_a_faithful_rewrite() -> None:
    orig = "cd /r && git commit -m %s" % shlex.quote(MSG)
    good = "git -C /r commit -m %s" % shlex.quote(MSG)
    assert g._offer_round_trips(orig, good, ["/r"])


def test_round_trip_rejects_a_message_spliced_into_the_path() -> None:
    orig = "cd /r && git commit -m %s" % shlex.quote(MSG)
    bad = "git -C /r feat: x commit -m body"
    assert not g._offer_round_trips(orig, bad, ["/r"])


def test_multiline_commit_message_suggestion_round_trips(tmp_path: Path) -> None:
    (tmp_path / "r" / ".git").mkdir(parents=True)
    cmd = "cd %s/r && git commit -m %s" % (tmp_path, shlex.quote(MSG))
    out = _enveloped(g.check_offer_git_c)(cmd, "s", str(tmp_path))
    # offer-git-c is advisory-only (DR-475, 307ea22403): the text rides additionalContext.
    reason = out["hookSpecificOutput"]["additionalContext"]
    assert "\n" not in reason
    assert len(reason.encode("utf-8")) < 150
    assert "Did you mean" not in reason
    record = g.check_offer_git_c(cmd, "s", str(tmp_path))
    ready = [m for m in record.members if isinstance(m, ReadyCommand)]
    assert len(ready) == 1
    assert shlex.split(ready[0].text) == ["git", "-C", "%s/r" % tmp_path, "commit", "-m", MSG]


def test_unfaithful_suggestion_is_omitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "r" / ".git").mkdir(parents=True)
    monkeypatch.setattr(g, "_offer_round_trips", lambda *a: False)
    cmd = "cd %s/r && git commit -m %s" % (tmp_path, shlex.quote(MSG))
    out = _enveloped(g.check_offer_git_c)(cmd, "s", str(tmp_path))
    reason = out["hookSpecificOutput"]["additionalContext"]
    assert "permissionDecision" in out["hookSpecificOutput"]
    assert "Did you mean" not in reason
    assert "-C" in reason
