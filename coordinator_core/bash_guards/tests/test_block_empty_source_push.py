"""block_empty_source_push: empty or unproven-variable push sources are denied."""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards import block_empty_source_push as guard
from coordinator_core.guard_messages.testing import envelope_of

SHA = "0123456789abcdef0123456789abcdef01234567"

DENIED = [
    "git push origin $C:refs/heads/x",
    "git push origin :refs/heads/x",
    "git push --delete origin x",
    "git push origin -d x",
    "git push -df origin x",
    'git push origin "${C}":main',
    "git push origin +$C:refs/heads/x",
    "git push origin $(git rev-parse FETCH_HEAD):refs/heads/x",
    "cd /tmp && git push origin $C:refs/heads/x",
    'SHA=; git push origin "$SHA:refs/heads/c"',
    'SHA=$(git rev-parse HEAD); git push origin "$SHA:refs/heads/c"',
    'SHA=abc; SHA=; git push origin "$SHA:refs/heads/c"',
    'SHA=abc; unset SHA; git push origin "$SHA:refs/heads/c"',
    'SHA=abc; git push origin "$OTHER:refs/heads/c"',
    'git push origin "$SHA:refs/heads/c" && SHA=abc',
    'SHA=abc git push origin "$SHA:refs/heads/c"',
    'false || SHA=abc; git push origin "$SHA:refs/heads/c"',
    '[ -n "$SHA" ] || git push origin "$SHA:refs/heads/c"',
    '[ -n "$SHA" ]; git push origin "$SHA:refs/heads/c"',
    '[ -n "$SHA" ] && true || git push origin "$SHA:refs/heads/c"',
    '[ -n $SHA ] && git push origin "$SHA:refs/heads/c"',
    '[ -n "$OTHER" ] && git push origin "$SHA:refs/heads/c"',
    '[ -n "$SHA" ] && SHA= && git push origin "$SHA:refs/heads/c"',
    '( SHA=abc ); git push origin "$SHA:refs/heads/c"',
    '( [ -n "$SHA" ] ) && git push origin "$SHA:refs/heads/c"',
    'SHA=abc | cat; git push origin "$SHA:refs/heads/c"',
    'SHA=abc & git push origin "$SHA:refs/heads/c"',
    'true && SHA=abc; git push origin "$SHA:refs/heads/c"',
    'bash -c \'SHA=abc; git push origin "$SHA:refs/heads/c"\'',
    'SHA=abc; git push origin "${SHA}x$OTHER:refs/heads/c"',
    'SHA=abc; for SHA in ""; do git push origin "$SHA:refs/heads/c"; done',
    'SHA=abc; git push --delete origin "$SHA"',
    'SHA=abc; git push origin ":refs/heads/c"',
]

ALLOWED = [
    f"git push origin {SHA}:refs/heads/x",
    "git push origin main",
    "git push",
    "git push --dry-run origin :x",
    "git push -n origin $C:x",
    "git push origin HEAD:refs/heads/x",
    "git status",
    'SHA=abc; git push origin "$SHA:refs/heads/candidate"',
    f'SHA={SHA} && git push origin "${{SHA}}:refs/heads/candidate"',
    'export SHA=abc; git push origin +"$SHA:refs/heads/candidate"',
    'A=1\nSHA=abc\ngit push origin "$SHA:refs/heads/candidate"',
    'SHA=abc; false || git push origin "$SHA:refs/heads/candidate"',
    '[ -n "$SHA" ] && git push origin "$SHA:refs/heads/candidate"',
    'test -n "$SHA" && git push origin "$SHA:refs/heads/candidate"',
    '[[ -n $SHA ]] && git push origin "$SHA:refs/heads/candidate"',
    '[ -n "${SHA}" ] && echo ok && git push origin "$SHA:refs/heads/candidate"',
    'git push origin "${SHA:?}:refs/heads/candidate"',
    'git push origin "${SHA:?no sha}:refs/heads/candidate"',
]


def _payload(cmd, env=None, tool="Bash"):
    p = {"tool_name": tool, "tool_input": {"command": cmd}, "cwd": "/tmp"}
    if env is not None:
        p["env"] = env
    return p


@pytest.mark.parametrize("cmd", DENIED)
def test_denied(cmd):
    assert guard.check(_payload(cmd)) is not None


@pytest.mark.parametrize("cmd", ALLOWED)
def test_allowed(cmd):
    assert guard.check(_payload(cmd)) is None


@pytest.mark.parametrize("cmd", DENIED)
def test_override_env_allows(cmd):
    assert guard.check(_payload(cmd, env={guard.OVERRIDE_ENV: "1"})) is None


def test_override_value_other_than_one_still_denies():
    assert guard.check(_payload(DENIED[0], env={guard.OVERRIDE_ENV: "0"})) is not None


def test_non_command_tool_ignored():
    assert guard.check(_payload(DENIED[0], tool="Read")) is None


def test_deny_message_names_anchor_not_override_key():
    text = str(envelope_of(guard.check(_payload(DENIED[0]))))
    assert guard.ANCHOR in text
    assert guard.OVERRIDE_ENV not in text


def test_deny_names_delete_only_route():
    text = str(envelope_of(guard.check(_payload(DENIED[1]))))
    assert "consolidate-assemble delete-only" in text


def test_interface():
    assert guard.CLASS == "hard-deny"
    assert guard.OVERRIDE_ENV == "COORDINATOR_OVERRIDE_PUSH_DELETE"


def test_explicit_delete_names_irreversible_not_empty_source():
    text = str(envelope_of(guard.check(_payload("git push --delete origin refs/arms/x"))))
    assert "deletes a remote ref, which is irreversible" in text
    assert "G-EM" in text
    assert "explicit 40-char sha" not in text


def test_denial_for_unresolved_variable_names_both_safe_forms():
    text = str(envelope_of(guard.check(_payload("git push origin $C:refs/heads/x"))))
    assert '[ -n "$SHA" ] &&' in text
    assert "${SHA:?}" in text
    assert "<literal>" in text


def test_override_still_allows_unproven_variable():
    cmd = '[ -n "$SHA" ] || git push origin "$SHA:x"'
    assert guard.check(_payload(cmd)) is not None
    assert guard.check(_payload(cmd, env={guard.OVERRIDE_ENV: "1"})) is None
