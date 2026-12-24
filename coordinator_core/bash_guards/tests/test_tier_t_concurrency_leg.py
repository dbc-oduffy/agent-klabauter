"""Tests for the TIER-T CONCURRENCY leg (leg 0.5) of check_test_suite_invocation.

What this leg must do: route a DISPATCHED caller's scoped test run through
``with-tier-t-slot``, so the box can bound how many execute at once.

What it must NOT do, and what half these tests are here to pin: narrow the
Tier-T carve-out. Scoped runs stay permitted for everyone -- the leg is a
resource control, not an authority one, and the EM is untouched. A future
reader who "simplifies" this into an authority check breaks DoE's R9 ruling and
the pre-existing-failure verification workflow it protects; the tests below are
what should stop them. ``test_this_leg_never_denies`` is the load-bearing one:
the first version of this leg DID deny, and turned 29 existing assertions red
at once. Those assertions were right and the leg was wrong.
"""

from __future__ import annotations

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.bash_guards import check_test_suite_invocation as guard
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


def _payload(command, *, agent: bool = True, cwd=None, tool: str = "Bash"):
    p = {"tool_name": tool, "tool_input": {"command": command}}
    if cwd is not None:
        p["cwd"] = cwd
    if agent:
        p["agent_id"] = "a-dispatched-agent-1"
    return p


def _verdict(command, *, agent: bool = True, cwd=None):
    return _enveloped(guard.check)(_payload(command, agent=agent, cwd=cwd))


def _decision(out):
    if out is None:
        return "none"
    return out["hookSpecificOutput"]["permissionDecision"]


def _rewrite(out):
    if out is None:
        return None
    return out["hookSpecificOutput"].get("updatedInput", {}).get("command")


def _slotted(command, *, cwd=None, agent: bool = True):
    out = _verdict(command, agent=agent, cwd=cwd)
    assert _decision(out) != "deny", "this leg must never deny"
    return (_rewrite(out) or "").startswith("with-tier-t-slot -- ")


PROCESS_LOAD_STOP_FOR = {"test-and-script-runs-outside-budget": "test_an_unslotted_run_put_back_turns_the_check_red"}


@pytest.fixture
def repo(tmp_path: Path) -> str:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8"
    )
    (tmp_path / ".git").mkdir()
    (tmp_path / "tests").mkdir()
    return str(tmp_path)


@pytest.mark.parametrize("command", [
    "python3 -m pytest tests/test_a.py",
    "python3 -m pytest tests/test_a.py::test_case",
    "pytest tests/test_a.py",
    "pytest tests/test_a.py -k some_expression",
])
def test_subagent_scoped_run_is_routed_through_the_slot_wrapper(command, repo) -> None:
    assert _slotted(command, cwd=repo)


def test_this_leg_never_denies(repo) -> None:
    """The property that keeps it a RESOURCE control rather than an authority one.

    If this ever fails, the leg has become a refusal and DR-088's Tier-T
    carve-out has moved -- which is not this repo's call to make.
    """
    for command in ("pytest tests/test_a.py", "pytest tests/test_a.py -k expr",
                    "cd sub && pytest tests/test_a.py"):
        assert _decision(_verdict(command, cwd=repo)) != "deny"


def test_a_subagent_run_naming_no_test_file_is_left_to_the_admission_deny(repo) -> None:
    assert _decision(_verdict("pytest -k expr", cwd=repo)) == "deny"


def test_the_rewrite_preserves_the_callers_command_exactly(repo) -> None:
    out = _verdict("pytest tests/test_a.py::test_case -q", cwd=repo)
    assert _rewrite(out) == "with-tier-t-slot -- pytest tests/test_a.py::test_case -q"


def test_the_note_says_nothing_is_refused(repo) -> None:
    out = _verdict("pytest tests/test_a.py", cwd=repo)
    note = out["hookSpecificOutput"]["additionalContext"].lower()
    assert "nothing is being refused" in note
    assert "nothing to ask for" in note


def test_a_chained_command_is_advised_not_rewritten(repo) -> None:
    out = _verdict("cd sub && pytest tests/test_a.py", cwd=repo)
    assert _decision(out) == "allow"
    assert _rewrite(out) is None
    assert "with-tier-t-slot" in out["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("command", [
    "with-tier-t-slot -- pytest tests/test_a.py",
    "with-tier-t-slot -- python3 -m pytest tests/test_a.py::test_case",
    "cd sub && with-tier-t-slot -- pytest tests/test_a.py",
    "with-tier-t-slot --wait 60 -- pytest tests/test_a.py",
])
def test_already_wrapped_runs_are_left_completely_alone(command, repo) -> None:
    assert _verdict(command, cwd=repo) is None


def test_a_decoy_wrapped_segment_does_not_license_a_bare_runner(repo) -> None:
    out = _verdict("with-tier-t-slot -- true && pytest tests/test_a.py", cwd=repo)
    assert out is not None
    assert "with-tier-t-slot" in out["hookSpecificOutput"].get("additionalContext", "")


@pytest.mark.parametrize("command", [
    "git status",
    "echo pytest",
    "ls tests/",
    "cat tests/test_a.py",
])
def test_non_runner_commands_are_untouched(command, repo) -> None:
    assert _verdict(command, cwd=repo) is None


@pytest.mark.parametrize("command", [
    "pytest tests/test_a.py",
    "python3 -m pytest tests/test_a.py::test_case",
    "pytest -k some_expression",
])
def test_the_em_is_unaffected_by_this_leg(command, repo) -> None:
    assert _verdict(command, agent=False, cwd=repo) is None


def test_scoped_runs_remain_permitted_for_subagents(repo) -> None:
    bare = "pytest tests/test_a.py::test_the_agent_did_not_author"
    out = _verdict(bare, cwd=repo)
    assert _decision(out) == "allow"
    assert _rewrite(out) == f"with-tier-t-slot -- {bare}"


def test_leg_does_not_restate_a_deny_the_identity_leg_owns(repo) -> None:
    out = _enveloped(guard.check)(_payload("pytest", cwd=repo))
    assert out is not None
    text = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "with-tier-t-slot" not in text


def test_override_env_var_does_not_disarm_the_slot_leg_for_a_subagent(repo) -> None:
    p = _payload("pytest tests/test_a.py", cwd=repo)
    p["env"] = {"COORDINATOR_OVERRIDE_TEST_SUITE_INVOCATION": "1"}
    out = _enveloped(guard.check)(p)
    assert out is not None
    assert "with-tier-t-slot" in str(out)


def test_powershell_dialect_is_classified_too(repo) -> None:
    assert _slotted("pytest tests/test_a.py", cwd=repo)
    p = _payload("pytest tests/test_a.py", cwd=repo, tool="PowerShell")
    assert _enveloped(guard.check)(p) is not None


def test_an_unslotted_run_put_back_turns_the_check_red(repo, monkeypatch) -> None:
    """Without the slot leg a dispatched run goes unbounded, and the routing check sees it."""
    monkeypatch.setattr(guard, "_tier_t_slot_verdict", lambda *a, **k: None)
    with pytest.raises(AssertionError):
        test_subagent_scoped_run_is_routed_through_the_slot_wrapper("pytest tests/test_a.py", repo)
