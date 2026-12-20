"""Subagent guard: checkout/switch forms that move HEAD are denied; path checkouts and text mentions keep their verdicts."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from coordinator_core.bash_guards import block_subagent_destructive_action as guard
from coordinator_core.bash_guards.dispatch import evaluate_payload_json
from coordinator_core.guard_messages.testing import envelope_of


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "README.md").write_text("x")
    return root


def _run(command: str, cwd: Path, *, agent: bool = True, tool: str = "Bash", session: str = "sess1"):
    payload = {
        "tool_name": tool,
        "tool_input": {"command": command},
        "session_id": session,
        "cwd": str(cwd),
    }
    if agent:
        payload["agent_id"] = "deadbeef0123"
        payload["agent_type"] = "coordinator:executor"
    return envelope_of(guard.check(payload))


DENIED = [
    "git checkout abc1234",
    "git checkout main",
    "git checkout -",
    "git checkout --detach",
    "git checkout --detach HEAD~1",
    "git checkout -d abc1234",
    "git checkout -b new-branch",
    "git checkout -b new-branch origin/main",
    "git checkout --orphan fresh",
    "git checkout -t origin-branch",
    "git switch main",
    "git switch -",
    "git switch -c new-branch",
    "git switch --create new-branch",
    "git switch --detach HEAD~1",
    "git switch -d abc1234",
]

ALLOWED = [
    "git checkout",
    "git checkout README.md",
    "git checkout HEAD~1 README.md",
    "git checkout --ours README.md",
    "git switch",
    "git switch --help",
    "echo 'git switch main'",
    "grep -n 'git checkout main' README.md",
    "git commit -m 'git checkout main'",
    "git status",
]


@pytest.mark.parametrize("command", DENIED)
def test_head_move_denied_for_a_subagent(repo, command) -> None:
    out = _run(command, repo)
    assert out is not None, command
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "moves HEAD" in reason
    assert "git show" in reason and "git diff" in reason


@pytest.mark.parametrize("command", DENIED)
def test_head_move_allowed_without_agent_id(repo, command) -> None:
    assert _run(command, repo, agent=False) is None


@pytest.mark.parametrize("command", ALLOWED)
def test_non_moving_forms_allowed(repo, command) -> None:
    assert _run(command, repo) is None, command


@pytest.mark.parametrize(
    "command",
    [
        "git checkout abc1234 -- README.md",
        "git checkout -- README.md",
    ],
)
def test_path_checkouts_keep_their_pathspec_deny(repo, command) -> None:
    out = _run(command, repo)
    assert out is not None
    assert "git checkout <pathspec>" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "bash -c 'git switch main'",
        "git -C . switch main",
        "echo hi && git checkout abc1234",
        "git status; git switch -c topic",
        "git switch -C new-branch",
        "git switch --force-create new-branch",
    ],
)
def test_wrapped_and_chained_forms_denied(repo, command) -> None:
    out = _run(command, repo)
    assert out is not None, command


def test_powershell_form_denied(repo) -> None:
    out = _run("git switch main", repo, tool="PowerShell")
    assert out is not None
    assert "moves HEAD" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_unresolvable_cwd_counts_as_shared() -> None:
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "git checkout abc1234"},
        "session_id": "sess1",
        "cwd": None,
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:executor",
    }
    assert envelope_of(guard.check(payload)) is not None


def test_scratchpad_fixture_repo_keeps_todays_verdict_and_other_repos_deny(tmp_path, monkeypatch) -> None:
    temp = tmp_path / "tmp"
    fixture = temp / "claude" / "proj" / "sess-hm" / "scratchpad" / "fixture"
    (fixture / ".git").mkdir(parents=True)
    shared = tmp_path / "shared"
    (shared / ".git").mkdir(parents=True)
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(temp))
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    fx = str(fixture).replace("\\", "/")
    assert _run(f"git -C {fx} switch -c topic", shared, session="sess-hm") is None
    assert _run(f"git -C {fx} checkout abc1234", shared, session="sess-hm") is None
    assert _run("git checkout abc1234", fixture, session="sess-hm") is None
    assert _run("git checkout abc1234", shared, session="sess-hm") is not None
    assert _run(f"git -C {fx} switch -c topic", shared, session="other-session") is not None


def test_dispatch_entry_denies_with_agent_id_and_is_silent_without(repo) -> None:
    import json

    base = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "session_id": "probe",
        "cwd": str(repo),
        "tool_input": {"command": "git switch main"},
    }
    with_agent = dict(base, agent_id="deadbeef0123", agent_type="coordinator:executor")
    denied = evaluate_payload_json(json.dumps(with_agent))
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "git diff" in denied["hookSpecificOutput"]["permissionDecisionReason"]
    assert not evaluate_payload_json(json.dumps(base))
