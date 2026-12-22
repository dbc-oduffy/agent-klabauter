"""Pins read-only `git grep` from a repo root as allowed by guard-recursive-grep-repo-root,
while recursive grep, find -exec grep and find|xargs grep over a root stay denied, and the
deny message's recommended `git grep` form itself passes the guard (check and live dispatch)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.bash_guards import dispatch, guard_recursive_grep_repo_root as guard

TRIPWIRE = "DENY-RECURSIVE-GREP-REPO-ROOT"


@pytest.fixture()
def repo(tmp_path: Path) -> str:
    (tmp_path / ".git").mkdir()
    for sub in ("state/warp", "state/cross-repo", "docs/plans"):
        (tmp_path / sub).mkdir(parents=True)
    return str(tmp_path)


def _check(command: str, cwd: str):
    return guard.check({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})


ALLOWED = [
    "git grep -n -i -E 'foo|bar' -- state/warp state/cross-repo docs/plans",
    "git grep -n -i -E 'foo|bar' -- state/warp state/cross-repo docs/plans | head",
    "git grep -n -i -E 'foo|bar' -- state/warp state/cross-repo docs/plans 2>/dev/null | head -40",
    "git grep -n -i -E x -- state/warp state/cross-repo docs/plans | sort | uniq -c",
    "git grep -n x -- state/warp | grep -v y | wc -l",
    "git grep -n x",
    "git grep -n x .",
    "git grep -n x -- .",
    "git grep -rn x -- docs/plans",
    "git grep --recurse-submodules -n x -- state/warp state/cross-repo docs/plans",
    "git -C . grep -n x -- docs/plans | cut -c1-80",
    "git --no-pager grep -l x -- docs | xargs grep -n y",
]

DENIED = [
    "grep -rn x .",
    "grep -rn x state/warp state/cross-repo docs/plans",
    "find . -exec grep -l x {} \\;",
    "find . -type f | xargs grep -l x",
    "git grep -l x -- docs | grep -rn y",
]


@pytest.mark.parametrize("command", ALLOWED)
def test_git_grep_from_repo_root_is_allowed(repo: str, command: str) -> None:
    assert _check(command, repo) is None


@pytest.mark.parametrize("command", DENIED)
def test_recursive_walks_over_repo_root_stay_denied(repo: str, command: str) -> None:
    assert _check(command, repo) is not None


def test_deny_message_recommended_git_grep_form_passes(repo: str) -> None:
    record = _check("grep -rn x .", repo)
    assert record is not None
    text = record.em_text
    match = re.search(r"`(git grep <pattern> -- <pathspec>)`", text)
    assert match, text
    recommended = match.group(1).replace("<pattern>", "foo").replace("<pathspec>", "state/warp docs/plans")
    assert recommended.startswith("git grep ")
    assert _check(recommended, repo) is None
    assert _check(recommended + " | head", repo) is None


def _dispatch(command: str, cwd: str):
    raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd,
                      "session_id": "git-grep-pin", "hook_event_name": "PreToolUse"})
    return dispatch.evaluate_payload_json(raw, verdict_only=True)


def _denied_by_tripwire(out) -> bool:
    return TRIPWIRE in json.dumps(out) if out else False


def test_live_dispatch_allows_git_grep_and_denies_recursive_grep() -> None:
    root = str(Path(__file__).resolve().parents[3])
    assert not _denied_by_tripwire(
        _dispatch("git grep -n -i -E x -- state/warp state/cross-repo docs/plans | head", root))
    assert _denied_by_tripwire(_dispatch("grep -rn x .", root))
