"""The engine's read-only `git -C <path> status --porcelain` pollution snapshot passes
block_subagent_destructive_action on every shell path, while destructive git and unknown global
options through `-C` still deny."""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards import block_subagent_destructive_action as guard

pytestmark = pytest.mark.complete

_STATUS = "status --porcelain --untracked-files=all"
_DRIVE = "D" + ":"
_REPOS = (f"{_DRIVE}/agent-klabauter", f"{_DRIVE}\\agent-klabauter", "/srv/agent-klabauter")


def _payload(tool_name: str, command: str) -> dict:
    return {
        "tool_name": tool_name,
        "tool_input": {"command": command},
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:executor",
        "session_id": "sess1",
        "cwd": None,
    }


def _quoted(repo: str, style: str) -> str:
    return {"bare": repo, "double": f'"{repo}"', "single": f"'{repo}'"}[style]


_STYLES = ("bare", "double", "single")

_PS_FORMS = (
    "git -C {r} {s}",
    "git -C {r} {s} -- a.py b.py",
    "git -C {r} {s} 2>&1",
    "git -C {r} {s} | Select-Object -First 5",
    "git -C {r} {s} | Out-File -FilePath out.txt",
    "git --no-optional-locks -C {r} {s}",
)

_BASH_FORMS = (
    "git -C {r} {s}",
    "git -C {r} {s} -- a.py b.py",
    "git -C {r} {s} 2>&1",
    "git -C {r} {s} | head -5",
    "git -C {r} {s} > out.txt",
    "git --no-optional-locks -C {r} {s}",
)


@pytest.mark.parametrize("repo", _REPOS)
@pytest.mark.parametrize("style", _STYLES)
@pytest.mark.parametrize("form", _PS_FORMS)
def test_powershell_status_snapshot_allows(form: str, style: str, repo: str) -> None:
    cmd = form.format(r=_quoted(repo, style), s=_STATUS)
    assert guard.check(_payload("PowerShell", cmd)) is None, cmd


@pytest.mark.parametrize("repo", _REPOS)
@pytest.mark.parametrize("style", _STYLES)
@pytest.mark.parametrize("form", _BASH_FORMS)
def test_bash_status_snapshot_allows(form: str, style: str, repo: str) -> None:
    cmd = form.format(r=_quoted(repo, style), s=_STATUS)
    assert guard.check(_payload("Bash", cmd)) is None, cmd


@pytest.mark.parametrize("repo", _REPOS)
@pytest.mark.parametrize("style", _STYLES)
@pytest.mark.parametrize("tool", ("PowerShell", "Bash"))
@pytest.mark.parametrize(
    "destructive",
    ("reset --hard", "clean -fdx", "reset --hard -- a.py", "clean -fdx -- a.py"),
)
def test_destructive_git_through_dash_c_still_denies(
    destructive: str, tool: str, style: str, repo: str
) -> None:
    cmd = f"git -C {_quoted(repo, style)} {destructive}"
    assert guard.check(_payload(tool, cmd)) is not None, cmd


@pytest.mark.parametrize("style", _STYLES)
@pytest.mark.parametrize("tool", ("PowerShell", "Bash"))
def test_unknown_global_option_still_denies(tool: str, style: str) -> None:
    cmd = f"git --namespace {_quoted(_REPOS[0], style)} status push --force"
    assert guard.check(_payload(tool, cmd)) is not None, cmd


@pytest.mark.parametrize("style", _STYLES)
def test_powershell_unknown_global_option_denies_even_a_status(style: str) -> None:
    cmd = f"git --namespace {_quoted(_REPOS[0], style)} {_STATUS} -- a.py"
    assert guard.check(_payload("PowerShell", cmd)) is not None, cmd


@pytest.mark.parametrize("repo", _REPOS)
@pytest.mark.parametrize("style", ("double", "single"))
def test_legacy_fallback_resolves_quoted_dash_c_operand(repo: str, style: str) -> None:
    cmd = f"git -C {_quoted(repo, style)} status --porcelain -- a.py"
    assert guard._evaluate_legacy_powershell_git(cmd) is None
    destructive = f"git -C {_quoted(repo, style)} reset --hard -- a.py"
    assert guard._evaluate_legacy_powershell_git(destructive) is not None
