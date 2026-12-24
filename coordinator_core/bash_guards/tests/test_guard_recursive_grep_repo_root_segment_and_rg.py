"""Pins guard-recursive-grep-repo-root: the deny's Command: names the offending segment, and a
scoped `rg <pattern> <subpath>` is allowed while root-wide and recursive-grep forms stay denied."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from coordinator_core.bash_guards import guard_recursive_grep_repo_root as guard

REPRO_ALLOWED = (
    'cd /Users/example-operator/X/coordinator-content-repo; git grep -l -e "645394" -e "general-work-group-em-xrepo" '
    "-- state/warp state/cross-repo docs/plans | head -30; "
    'rg -l "645394|general-work-group-em-xrepo" state/warp | head -30; '
    "cat setup/check_cross_repo_exemption_named.py"
)
REPRO_DENIED = (
    'cd /Users/example-operator/X/coordinator-content-repo; grep -rl "general-work-group-em\\|645394" state/warp '
    "state/cross-repo 2>/dev/null | head -40; "
    "ls state/warp | grep -i -E \"general|group|xrepo|cross\""
)


@pytest.fixture()
def repo(tmp_path: Path) -> str:
    (tmp_path / ".git").mkdir()
    for sub in ("state/warp", "state/cross-repo", "docs/plans", "setup"):
        (tmp_path / sub).mkdir(parents=True)
    return str(tmp_path)


def _check(command: str, cwd: str):
    return guard.check({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})


def _command_field(record) -> str:
    match = re.search(r"Command: (.*)\n", record.em_text)
    assert match, record.em_text
    return match.group(1)


def test_doe_repro_with_scoped_rg_is_allowed(repo: str) -> None:
    assert _check(REPRO_ALLOWED, repo) is None


def test_doe_repro_with_grep_rl_is_denied_and_names_that_segment(repo: str) -> None:
    record = _check(REPRO_DENIED, repo)
    assert record is not None
    field = _command_field(record)
    assert field.startswith("grep -rl "), field
    assert "state/warp" in field
    assert "cd /Users" not in field
    assert "ls state/warp" not in field


def test_allowed_leading_segments_are_not_quoted_as_the_command(repo: str) -> None:
    record = _check("git grep -n x -- docs/plans | head; grep -rn x .", repo)
    assert record is not None
    field = _command_field(record)
    assert field.startswith("grep -rn x ."), field
    assert "git grep" not in field


@pytest.mark.parametrize("command", [
    "rg -l foo state/warp",
    "rg -l foo state/warp | head -30",
    "rg foo state/warp state/cross-repo",
    "rg foo docs/plans",
])
def test_rg_over_named_subpath_is_allowed(repo: str, command: str) -> None:
    assert _check(command, repo) is None


@pytest.mark.parametrize("command", [
    "rg foo",
    "rg foo .",
    "rg foo ./",
    "rg -l foo ..",
    "rg --no-ignore foo state/warp",
    "rg -uu foo state/warp",
    "rg foo node_modules",
    "rg foo corpus",
    "grep -r foo .",
    "grep -R foo .",
    "grep -rl foo state/warp state/cross-repo",
    "grep -rl foo state/warp",
    "find . -exec grep -l foo {} \\;",
    "find . -type f | xargs grep -l foo",
    "find . -name '*.py' -print0 | xargs -0 grep foo",
    "xargs grep -rl foo",
])
def test_root_wide_and_recursive_forms_stay_denied(repo: str, command: str) -> None:
    assert _check(command, repo) is not None


@pytest.mark.parametrize("command", [
    "rg -n -o '<foo>' docs/README.md",
    "rg -n '<a href' docs/plans",
    'rg -n ">" docs/plans',
    "rg -n '&' docs/plans",
    "rg -n \\<foo docs/plans",
    "rg -n '&>x' docs/plans",
    "grep -rn '<foo>' docs/plans",
    "rg -n foo docs/plans 2>/dev/null",
    "rg -n foo docs/plans 2> /dev/null",
    "rg -n foo docs/plans > out.txt",
])
def test_quoted_redirect_characters_are_the_pattern(repo: str, command: str) -> None:
    assert _check(command, repo) is None


@pytest.mark.parametrize("command", [
    "rg -n -o '<foo>' .",
    "rg '<foo>'",
    "rg foo . 2>/dev/null",
    "rg '<foo>' ..",
    "grep -rn '<foo>' .",
    "grep -rn X '>' .",
    "rg '<foo>'> out.txt",
    "echo 'x>'& grep -rn foo .",
])
def test_quoted_redirect_characters_do_not_hide_a_root_target(repo: str, command: str) -> None:
    assert _check(command, repo) is not None


def test_nested_shell_segment_is_named(repo: str) -> None:
    record = _check("echo ok; bash -c 'grep -rn foo .'", repo)
    assert record is not None
    assert _command_field(record).startswith("grep -rn foo ."), _command_field(record)
