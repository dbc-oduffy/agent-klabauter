"""Quoted rm text in a read-only search is allowed; executed quoted text is denied,
both asked through `hooks.dispatch_event`.

Every command here is only asked about. Nothing is ever run.
"""

from __future__ import annotations

import os
import subprocess
import tempfile

import pytest

from coordinator_core.bash_guards import destructive_rm_support
from coordinator_core.testing import git_setup
from coordinator_core.hooks.event_dispatch import dispatch_event
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_LINE_1 = (
    'git grep -n "rm -rf build\\|\'build\'\\], *shell\\|rm -r build" -- '
    "coordinator_core coordinator | cut -c1-190 | head -50"
)
_LINE_2 = 'git grep -lE "protected_rm|rm -rf" -- coordinator_core/warm | head -20'

_ALLOWED = [
    _LINE_1,
    _LINE_2,
    "git grep -n 'x|rm -rf coordinator' -- coordinator_core",
    'git grep -n "x; rm -rf coordinator" -- coordinator_core',
    "git grep -n 'x && rm -rf coordinator' -- coordinator_core",
    "git --no-pager grep -n 'x & rm -rf coordinator'",
    'grep -rn "x; rm -rf coordinator" coordinator_core',
    "rg 'x|rm -rf coordinator' coordinator_core",
    'LC_ALL=C egrep "x;rm -rf coordinator" coordinator/a.py',
    "cd coordinator && grep -n 'x; rm -rf coordinator' a.py",
    'git grep "x|rm -rf coordinator" | wc -l',
    'git grep "x|rm -rf coordinator" | sort | uniq -c',
    'grep -rn "bash|rm -rf coordinator" coordinator_core',
    "git grep -n 'x|rm -rf coordinator' 2>&1 | head -5",
    "git grep -n 'x|rm -rf coordinator' 2>/dev/null",
]

_DELETE = "rm -rf coordinator"
_AFTER = "true; rm -rf coordinator"

_REFUSED = [
    _DELETE,
    "rm -rf coordinator_core",
    "rm -rf coordinator_core/warm",
    "'r''m' -rf coordinator",
    'rm -rf "coordinator"',
]
for _join in ("; ", " && ", " || ", " | ", "\n"):
    _REFUSED.append('git grep "a|b"' + _join + _DELETE)
    _REFUSED.append(_DELETE + _join + 'git grep "a|b"')
for _text in (_DELETE, _AFTER):
    _REFUSED += [
        'bash -c "%s"' % _text,
        "sh -c '%s'" % _text,
        'eval "%s"' % _text,
        "echo $(%s)" % _text,
        "echo `%s`" % _text,
        'echo "`%s`"' % _text,
        'echo "$(%s)"' % _text,
        "git grep \"$(%s)\"" % _text,
        "echo '%s' | sh" % _text,
        'echo "%s" | bash' % _text,
        "printf '%%s' '%s' | sudo bash -s" % _text,
        "bash <<< '%s'" % _text,
        "git grep -h '%s' | sh" % _text,
        "git grep -h '%s' | $SHELL" % _text,
        "echo '%s' | setsid sh" % _text,
        "echo '%s' | 2>/dev/null sh" % _text,
    ]
_REFUSED += [
    "trap 'true; rm -rf coordinator' EXIT",
    "ssh host 'true; rm -rf coordinator'",
    "git grep -O'sh -c \"true; rm -rf coordinator\"' x",
    "rg --pre 'true; rm -rf coordinator' x",
    "grep -h 'x; rm -rf coordinator' a > run.sh; bash run.sh",
    'grep a \\" ; rm -rf coordinator ; echo \\"',
    'grep "a\\" ; rm -rf coordinator ; echo \\"b"',
    'grep "a; rm -rf coordinator',
    "git grep -h 'true; rm -rf coordinator' | while read l; do eval \"$l\"; done",
    "git grep -h 'true; rm -rf coordinator' | if true; then sh; fi",
    "git grep -h 'true; rm -rf coordinator' | docker exec -i box sh",
    "grep -h 'x; rm -rf coordinator' a > run.sh; ./run.sh",
]

_REFUSED += [
    "grep a $\\\n'a\\'' x; rm -rf coordinator #'",
    "git grep -h 'x; rm -rf coordinator' | sort --compress-program=sh",
    "git grep -h 'x; rm -rf coordinator' | sort -S 1b --compress-prog sh",
    "grep 'a\u2019 ; rm -rf coordinator ; echo '",
]
_REFUSED += [
    "grep x (iex 'cd .; rm -r coordinator; cd .')",
    "grep x =(eval 'true; rm -rf coordinator; true')",
]


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    """A repository whose named folders hold untracked files, with the temp and
    scratch names moved out of the way (tmp_path is under the OS temp dir)."""
    monkeypatch.setattr(destructive_rm_support, "_SCRATCH_DIR_NAMES", frozenset({"scratch"}))
    other_temp = tmp_path / "ostemp"
    other_temp.mkdir()
    root = tmp_path.resolve() / "work"
    for d in (root / "coordinator_core" / "warm", root / "coordinator"):
        d.mkdir(parents=True, exist_ok=True)
        (d / "a.py").write_text("a\n")
    git_setup.run(
        ["git", "init", "-q"],
        cwd=str(root),
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
        **no_console_creationflags(),
    )
    monkeypatch.setattr(tempfile, "tempdir", str(other_temp))
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    monkeypatch.chdir(root)
    return root.as_posix()


def _ask(command, cwd):
    out = dispatch_event(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": cwd,
            "session_id": "00000000-0000-0000-0000-000000000001",
        }
    )
    specific = out.get("hookSpecificOutput") or {}
    return specific.get("permissionDecision"), specific.get("permissionDecisionReason") or ""


@pytest.mark.parametrize("command", _ALLOWED)
def test_quoted_search_pattern_is_allowed(repo, command):
    decision, reason = _ask(command, repo)
    assert decision != "deny", reason


@pytest.mark.parametrize("command", _REFUSED)
def test_executed_delete_is_denied(repo, command):
    decision, reason = _ask(command, repo)
    assert decision == "deny", reason
