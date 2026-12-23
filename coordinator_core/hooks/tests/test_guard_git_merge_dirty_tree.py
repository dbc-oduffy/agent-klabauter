"""hooks.guard_git_merge_dirty_tree gives the recorded answers of guard-git-merge-dirty-tree.py."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.hooks import guard_git_merge_dirty_tree as op


def _recorded(verb: str, effect: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": (
        f"[guard] GUARD-GIT-MERGE-DIRTY-TREE: `{verb}` runs on a tree with 1 tracked path(s) carrying "
        "uncommitted changes this merge did not make; the merge set changes these paths too.\n  a.txt\n"
        f"Live sessions that may own these paths: alpha, beta.\n{effect} "
        "Do not stash, commit or discard these changes to get past this: they belong to another "
        "session. Report the paths and sessions to your EM, and proceed once the owner has "
        "committed or released them. Tripwire: GUARD-GIT-MERGE-DIRTY-TREE."
    )}}


_START = _recorded(
    "git merge",
    "A merge that conflicts is aborted and the abort reverts uncommitted edits in the files it touched.",
)
_ABORT = _recorded(
    "git merge --abort",
    "An abort resets every file the merge touched and reverts uncommitted edits there.",
)


@pytest.fixture
def git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list:
    """Canned git answers; returns the (subcommand, cwd) calls made."""
    calls: list = []
    top = tmp_path.as_posix()
    out = {
        "rev-parse": f"{top}\n{top}/MERGE_HEAD\nmain\n",
        "status": " M a.txt\0",
        "config": "branch.main.remote origin\nbranch.main.merge refs/heads/main\n",
        "diff": "a.txt\0",
    }

    def fake(args: list, *, cwd: str, timeout: float) -> SimpleNamespace:
        assert args[0] == "--no-optional-locks"
        calls.append((args[1], cwd))
        return SimpleNamespace(returncode=0, stdout=out[args[1]])

    monkeypatch.setattr(op, "run_git", fake)
    monkeypatch.setattr(op, "_live_session_names", lambda: ["alpha", "beta"])
    return calls


def _fire(cwd: Path, command: str, tool: str = "Bash") -> dict:
    return op._handler(
        {"payload": {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(cwd)}}
    )


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_merge_of_a_named_head_advises_with_three_git_calls(git: list, tmp_path: Path, tool: str) -> None:
    assert _fire(tmp_path, "git merge topic", tool) == _START
    assert [c[0] for c in git] == ["rev-parse", "status", "diff"]
    assert git[0][1] == str(tmp_path)


def test_bare_merge_reads_the_configured_head_with_four_git_calls(git: list, tmp_path: Path) -> None:
    assert _fire(tmp_path, "git merge") == _START
    assert [c[0] for c in git] == ["rev-parse", "status", "config", "diff"]


def test_abort_mid_merge_advises(git: list, tmp_path: Path) -> None:
    (tmp_path / "MERGE_HEAD").write_text("abc\n", encoding="utf-8")
    assert _fire(tmp_path, "git merge --abort") == _ABORT
    assert len(git) == 3


def test_abort_without_a_merge_is_silent_after_one_call(git: list, tmp_path: Path) -> None:
    assert _fire(tmp_path, "git merge --abort") == {}
    assert len(git) == 1


@pytest.mark.parametrize(
    "command",
    ["git status", "git merge --continue", "git merge-base a b", "echo git merge x", "git log --merges"],
)
def test_other_commands_make_no_git_call(git: list, tmp_path: Path, command: str) -> None:
    assert _fire(tmp_path, command) == {}
    assert git == []


@pytest.mark.parametrize(
    "payload",
    ["junk", {"payload": []}, {"tool_input": "git merge x"}, {"tool_input": {"command": "git merge x"}}],
)
def test_malformed_payload_is_silent_with_no_git_call(git: list, payload: object) -> None:
    assert op._handler(payload) == {}
    assert git == []


def test_session_facts_are_not_read_from_os_environ(
    git: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "worker")
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    assert _fire(tmp_path, "git merge topic") == _START


def test_the_roster_path_names_the_engines_own_file() -> None:
    assert op._ROSTER.is_file()
