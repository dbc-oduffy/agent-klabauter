"""A publish round is moved to a background task; nothing else is."""
import pytest

from coordinator_core.bash_guards.guard_background_publish import check_background_publish
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


def _payload(cmd, tool="Bash", **extra):
    return {"tool_name": tool, "tool_input": {"command": cmd, "description": "d", **extra}}


@pytest.mark.parametrize("cmd", [
    'python3 "$_mk/coordinator/bin/percolate-round.py" agent-klabauter --no-publish',
    "python3 coordinator/bin/publish.py agent-klabauter --no-commit > out.txt 2>&1",
    '"$_py" "$_sh/bin/percolate-round" coordinator-claude',
    "percolate-push agent-klabauter",
    r'python "$mk\coordinator\bin\percolate-round.py" x',
    "cd /x && timeout 550 python3 coordinator/bin/publish.py t --no-commit",
    "S=/tmp/s\npython3 coordinator/bin/percolate-round.py t > $S/r.txt 2>&1",
])
def test_publish_cli_is_backgrounded_with_input_preserved(cmd):
    out = _enveloped(check_background_publish)(_payload(cmd, timeout=400000))
    updated = out["hookSpecificOutput"]["updatedInput"]
    assert updated == {"command": cmd, "description": "d", "timeout": 400000, "run_in_background": True}
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_help_in_one_segment_does_not_shield_a_later_round():
    assert _enveloped(check_background_publish)(_payload("percolate-push --help && percolate-push t"))


def test_powershell_tool_is_covered():
    assert _enveloped(check_background_publish)(_payload("python x\\percolate-round.py t", tool="PowerShell"))


@pytest.mark.parametrize("cmd", [
    "grep -n publish coordinator/bin/publish.pyc",
    "python3 coordinator/bin/publish-allowlist-generate.py",
    "python3 coordinator/bin/percolate-gate.py branch0-gate agent-klabauter",
    "cat docs/percolate-round-notes.md",
    "git status",
    "grep -n gap coordinator/bin/percolate-round.py | head -3",
    "sed -n 1,5p coordinator/bin/publish.py",
    "grep -n 'percolate-push' some.log",
    "grep -nE 'foo|percolate-push' x.log",
    "grep 'a; percolate-round' x",
    'rg "(percolate-push|publish.py)" .',
    "echo x | grep -c percolate-push",
    "python3 coordinator/bin/coordinator-publish.py --help",
    "percolate-push -h",
    "python3 coordinator/bin/publish.py t --help",
    "python3 - <<'EOF'\nopen('coordinator/bin/publish.py')\nEOF",
])
def test_non_publish_commands_are_untouched(cmd):
    assert _enveloped(check_background_publish)(_payload(cmd)) is None


def test_already_backgrounded_is_untouched():
    assert _enveloped(check_background_publish)(_payload("percolate-push t", run_in_background=True)) is None


def test_other_tools_are_untouched():
    assert _enveloped(check_background_publish)(_payload("percolate-push t", tool="Read")) is None
