"""A pytest path list held in a shell variable assigned literal test files earlier in the same
command line is classified like the inline paths, for the EM and for a dispatched agent; an
unassigned, prefix-assigned or broad-valued variable keeps its refused verdict.

Spec backlink: coordinator_core/bash_guards/check_test_suite_invocation.py (bind_literal_operands)
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.bash_guards import check_test_suite_invocation as guard
from coordinator_core.git import git_state
from coordinator_core.guard_messages.testing import envelope_of

_AGENT = "a0123456789abcdef"
_A = "tests/unit/test_a.py"
_B = "tests/unit/test_b.py"


@pytest.fixture(autouse=True)
def _isolate_leg_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bash_guards import _test_run_admission as adm

    monkeypatch.setattr(adm, "over_admit_ceiling", lambda payload: None)
    monkeypatch.setattr(adm, "test_run_verdict", lambda *a, **k: adm.TestRunVerdict(True))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8"
    )
    (tmp_path / ".git").mkdir()
    unit = tmp_path / "tests" / "unit"
    unit.mkdir(parents=True)
    for name in ("test_a.py", "test_b.py"):
        (unit / name).write_text("", encoding="utf-8")
    monkeypatch.setattr(git_state, "read_index_paths", lambda _repo: frozenset())
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
    monkeypatch.setattr(guard, "_is_cloud_box", lambda payload: False)
    monkeypatch.setattr(guard, "_mutex_holder", lambda *a, **k: None)
    return tmp_path


def _decision(repo: Path, command: str, agent_id: str | None = None) -> str:
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess1",
        "cwd": str(repo),
    }
    if agent_id:
        payload["agent_id"] = agent_id
    verdict = envelope_of(guard.check(payload))
    return "none" if verdict is None else verdict["hookSpecificOutput"]["permissionDecision"]


_ASSIGNED_TWO_FILES = [
    f'FILES="{_A} {_B}"; pytest $FILES',
    f'FILES="{_A} {_B}"; python -m pytest -q ${{FILES}}',
    f'FILES="{_A} {_B}" && python -m pytest $FILES',
    f"FILES='{_A} {_B}'\npytest $FILES",
]

_REFUSED = [
    "FILES=tests; pytest $FILES",
    f'FILES="{_A} tests"; pytest $FILES',
    "pytest",
    "python -m pytest",
    "pytest -n auto",
    "python -m pytest -n auto -q",
    "pytest .",
    "python -m pytest -q tests",
    "FILES=$(git ls-files 'tests/*.py'); pytest $FILES",
    f"FILES={_A} pytest $FILES",
    f'FILES="{_A} {_B}"; FILES=tests; pytest $FILES',
    f'false && FILES="{_A} {_B}"; pytest $FILES',
    "for f in $(git ls-files); do pytest $f; done",
    "git ls-files | xargs pytest -q",
    "pytest `git ls-files`",
]

_ADVISED = [
    "pytest $FILES",
    "python -m pytest -q ${FILES}",
    'python -m pytest "$S/test_a.py" -q',
    f"pytest $FILES {_A}",
]

_ADMITTED_BOUND_EMBEDDED = ['S=tests/unit; python -m pytest "$S/test_a.py" -q']


@pytest.mark.parametrize("command", _ASSIGNED_TWO_FILES)
def test_em_assigned_variable_of_two_literal_files_is_admitted(repo, command) -> None:
    assert _decision(repo, command) == "none"


@pytest.mark.parametrize("command", _ASSIGNED_TWO_FILES)
def test_subagent_assigned_variable_of_two_literal_files_is_rewritten_not_denied(repo, command) -> None:
    assert _decision(repo, command, _AGENT) == "allow"


@pytest.mark.parametrize("agent_id", [None, _AGENT])
@pytest.mark.parametrize("command", _REFUSED)
def test_broad_or_bound_to_broad_run_keeps_its_refused_verdict(repo, command, agent_id) -> None:
    assert _decision(repo, command, agent_id) == "deny"


@pytest.mark.parametrize("agent_id", [None, _AGENT])
@pytest.mark.parametrize("command", _ADVISED)
def test_unresolvable_variable_path_is_advised_with_a_literal_rewrite_not_denied(repo, command, agent_id) -> None:
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess1",
        "cwd": str(repo),
    }
    if agent_id:
        payload["agent_id"] = agent_id
    verdict = envelope_of(guard._check_core(payload))
    assert verdict is not None
    out = verdict["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow"
    text = out.get("additionalContext", "") + out.get("permissionDecisionReason", "")
    assert "literally" in text and "pytest <tests/path/test_x.py" in text


@pytest.mark.parametrize("agent_id", [None, _AGENT])
@pytest.mark.parametrize("command", [
    "pytest -n auto $FILES",
    "python -m pytest -n auto -q ${FILES}",
    "python -m pytest -nauto $FILES",
    "python -m pytest --numprocesses=auto $FILES",
])
def test_unbounded_workers_over_an_opaque_path_are_denied(repo, command, agent_id) -> None:
    assert _decision(repo, command, agent_id) == "deny"


def test_subagent_unbounded_workers_over_opaque_and_literal_paths_are_denied(repo) -> None:
    assert _decision(repo, f"pytest -n auto $FILES {_A}", _AGENT) == "deny"


@pytest.mark.parametrize("agent_id", [None, _AGENT])
def test_bounded_workers_over_an_opaque_path_stay_advised(repo, agent_id) -> None:
    assert _decision(repo, "pytest -n 2 $FILES", agent_id) == "allow"


def _ps_decision(repo: Path, command: str, agent_id: str | None = None) -> str:
    payload = {
        "tool_name": "PowerShell",
        "tool_input": {"command": command},
        "session_id": "sess1",
        "cwd": str(repo),
    }
    if agent_id:
        payload["agent_id"] = agent_id
    verdict = envelope_of(guard.check(payload))
    return "none" if verdict is None else verdict["hookSpecificOutput"]["permissionDecision"]


@pytest.mark.parametrize("agent_id", [None, _AGENT])
@pytest.mark.parametrize("command", [
    '$FILES = "tests"; pytest $FILES',
    "$FILES = 'tests'; python -m pytest $FILES",
    '$FILES="tests"; pytest $FILES',
])
def test_powershell_assignment_bound_to_a_directory_is_denied_like_the_literal(repo, command, agent_id) -> None:
    assert _ps_decision(repo, command, agent_id) == "deny"


@pytest.mark.parametrize("agent_id", [None, _AGENT])
def test_powershell_assignment_bound_to_literal_files_is_not_denied(repo, agent_id) -> None:
    command = f'$FILES = "{_A} {_B}"; pytest $FILES'
    assert _ps_decision(repo, command, agent_id) in ("none", "allow")


_SCOPES = ["env:", "ENV:", "script:", "Script:", "global:", "GLOBAL:", "local:", "Local:"]


@pytest.mark.parametrize("agent_id", [None, _AGENT])
@pytest.mark.parametrize("scope", _SCOPES)
def test_scoped_powershell_assignment_bound_to_a_directory_is_denied(repo, scope, agent_id) -> None:
    command = f'${scope}FILES = "tests"; pytest ${scope}FILES'
    assert _ps_decision(repo, command, agent_id) == "deny"


@pytest.mark.parametrize("agent_id", [None, _AGENT])
@pytest.mark.parametrize("scope", _SCOPES)
def test_scoped_powershell_assignment_bound_to_literal_files_is_not_denied(repo, scope, agent_id) -> None:
    command = f'${scope}FILES = "{_A} {_B}"; pytest ${scope}FILES'
    assert _ps_decision(repo, command, agent_id) in ("none", "allow")


@pytest.mark.parametrize("agent_id", [None, _AGENT])
@pytest.mark.parametrize("scope", ["env:", "script:", "global:"])
def test_scoped_assignment_resolves_a_bare_reference_and_back(repo, scope, agent_id) -> None:
    assert _ps_decision(repo, f'${scope}FILES = "tests"; pytest $FILES', agent_id) == "deny"
    assert _ps_decision(repo, f'$FILES = "tests"; pytest ${scope}FILES', agent_id) == "deny"


def _advisory_text(repo: Path, command: str) -> str:
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess1",
        "cwd": str(repo),
        "agent_id": _AGENT,
    }
    verdict = envelope_of(guard._check_core(payload))
    assert verdict is not None
    out = verdict["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow"
    return out.get("additionalContext", "") + out.get("permissionDecisionReason", "")


@pytest.mark.parametrize("command", [
    "cd . && pytest $FILES",
    "pytest $FILES && echo done",
    f"cd . && pytest {_A} && pytest $FILES",
])
def test_subagent_multi_segment_opaque_path_carries_the_advisory(repo, command) -> None:
    text = _advisory_text(repo, command)
    assert "literally" in text and "pytest <tests/path/test_x.py" in text


def test_subagent_multi_segment_literal_paths_carry_no_opaque_advisory(repo) -> None:
    text = _advisory_text(repo, f"cd . && pytest {_A} {_B}")
    assert "pytest <tests/path/test_x.py" not in text


def test_assigned_variable_classifies_like_the_inline_paths(repo) -> None:
    inline = guard.classify_command(f"pytest {_A} {_B}", cwd=str(repo))
    held = guard.classify_command(f'FILES="{_A} {_B}"; pytest $FILES', cwd=str(repo))
    assert [m.tier for m in held] == [m.tier for m in inline]


@pytest.mark.parametrize("agent_id", [None, _AGENT])
@pytest.mark.parametrize("command", _ADMITTED_BOUND_EMBEDDED)
def test_assigned_variable_embedded_in_a_path_is_resolved_and_not_denied(repo, command, agent_id) -> None:
    assert _decision(repo, command, agent_id) in ("none", "allow")
