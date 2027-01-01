"""The Bash suite guard honours a live Group EM test-run grant and denies a subagent issuing one."""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards import check_test_suite_invocation as guard
from coordinator_core.group_em import box_registry, nomination, suite_grant
from coordinator_core.session import grant
from coordinator_core.session import grant_scope  # noqa: F401 - trap: a first import under the `repo` stub binds the stub for good
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

_FULL = "python -m pytest"
_ISSUE = 'tier-u-grant-cli group-em-grant x "y"'
_AGENT = "a0123456789abcdef"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\ntestpaths = [\"coordinator_core\"]\n", encoding="utf-8"
    )
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
    monkeypatch.setattr(guard, "_mutex_holder", lambda *a, **k: None)
    monkeypatch.setattr(grant, "check_tier_u_grant", lambda cwd=None, **k: (False, None))
    return tmp_path


def _payload(cmd, repo, agent_id=None):
    p = {"tool_name": "Bash", "tool_input": {"command": cmd}, "session_id": "s", "cwd": str(repo), "env": {}}
    if agent_id:
        p["agent_id"] = agent_id
    return p


def _reason(out):
    return out["hookSpecificOutput"]["permissionDecisionReason"]


def test_live_group_em_grant_clears_the_authority_leg(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suite_grant, "check_group_em_suite_grant", lambda *a, **k: (True, {"k": 1}))
    assert guard._tier_u_grant(str(repo)) == (True, {"k": 1})
    assert "with-suite-mutex" in _reason(_enveloped(guard.check)(_payload(_FULL, repo)))


def test_expired_group_em_grant_is_denied_with_both_remedy_lines(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suite_grant, "check_group_em_suite_grant", lambda *a, **k: (False, {"k": 1}))
    monkeypatch.setattr(nomination, "box_holder", lambda *a, **k: {"live": True})
    reason = _reason(_enveloped(guard.check)(_payload(_FULL, repo)))
    assert "with-suite-mutex -- python -m pytest" in reason
    assert "without an authorization grant" in reason
    assert 'tier-u-grant-cli group-em-grant <session> "<reason>"' in reason
    assert "tier-u-grant-cli grant pm" not in reason


def test_no_live_local_holder_names_the_cross_box_form(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suite_grant, "check_group_em_suite_grant", lambda *a, **k: (False, {"k": 1}))
    monkeypatch.setattr(box_registry, "local_box_id", lambda home=None: "box-abc123")
    for holder in (None, {"live": False}):
        monkeypatch.setattr(nomination, "box_holder", lambda *a, _h=holder, **k: _h)
        reason = _reason(_enveloped(guard.check)(_payload(_FULL, repo)))
        assert 'group-em-grant box-abc123:<session> "<reason>"' in reason
        assert 'group-em-grant <session>' not in reason
        assert "ask the PM" not in reason


def test_holder_read_error_fails_closed_to_the_cross_box_form(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(nomination, "box_holder", boom)
    monkeypatch.setattr(box_registry, "local_box_id", lambda home=None: "box-abc123")
    line = guard._group_em_grant_line()
    assert "box-abc123:<session>" in line
    assert "group-em-grant <session>" not in line


def test_pm_grant_record_is_returned_when_both_legs_miss(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = {"session_id": "z", "granted_by": "pm"}
    monkeypatch.setattr(grant, "check_tier_u_grant", lambda cwd=None, **k: (False, rec))
    monkeypatch.setattr(suite_grant, "check_group_em_suite_grant", lambda *a, **k: (False, {"k": 1}))
    assert guard._tier_u_grant(str(repo)) == (False, rec)


def test_group_em_reader_error_reads_ungranted(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(suite_grant, "check_group_em_suite_grant", boom)
    assert guard._tier_u_grant(str(repo)) == (False, None)


def test_subagent_issuing_group_em_grant_is_denied(repo) -> None:
    out = _enveloped(guard.check)(_payload(_ISSUE, repo, agent_id=_AGENT))
    assert out is not None
    assert "Group EM issues this grant itself" in _reason(out)


@pytest.mark.parametrize(
    "cmd",
    [
        "python coordinator/bin/tier-u-grant-cli.py group-em-grant x y",
        "tier-u-grant-cli.cmd group-em-grant x y",
    ],
)
def test_subagent_issue_denied_through_interpreter_and_suffix(repo, cmd) -> None:
    assert _enveloped(guard.check)(_payload(cmd, repo, agent_id=_AGENT)) is not None


def test_em_issuing_group_em_grant_is_not_denied_by_this_leg(repo) -> None:
    assert _enveloped(guard.check)(_payload(_ISSUE, repo)) is None


def test_subagent_other_grant_verbs_are_not_denied_by_this_leg(repo) -> None:
    assert _enveloped(guard.check)(_payload('tier-u-grant-cli read', repo, agent_id=_AGENT)) is None


@pytest.fixture
def carried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from coordinator_core.session import core
    from coordinator_core.session import measured_test_grant

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\ntestpaths = [\"coordinator_core\"]\n", encoding="utf-8"
    )
    sid = "11111111-2222-3333-4444-555555555555"
    sdir = repo / ".coordinator-local" / "coordinator-sessions" / sid
    sdir.mkdir(parents=True)
    # On a cloud box the suite needs no grant, so none would be minted.
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)
    monkeypatch.setattr(core, "resolve_session_id", lambda cwd=None: sid)
    monkeypatch.setattr(core, "session_dir", lambda s, cwd=None: str(sdir))
    monkeypatch.setattr(core, "ensure_session", lambda s, cwd=None: str(sdir))
    monkeypatch.setattr(grant.liveness, "session_live", lambda s, cwd=None: True)
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: str(repo))
    monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
    monkeypatch.setattr(guard, "_mutex_holder", lambda *a, **k: None)
    monkeypatch.setattr(suite_grant, "check_group_em_suite_grant", lambda *a, **k: (False, None))
    out = measured_test_grant.carry_measured_test_grant(
        ["coordinator_core/session"], "measured leg", session_id=sid, cwd=str(repo)
    )
    assert out["granted"] is True
    return repo


def _judged(cwd: str, positionals):
    return guard._scope_narrowed_grant(cwd, positionals, *guard._tier_u_grant(cwd))


def test_carried_measured_grant_admits_scoped_leg(carried) -> None:
    cwd = str(carried)
    scoped = guard._command_pytest_positionals(
        [["python", "-m", "pytest", "coordinator_core/session/tests/test_x.py::test_a", "-q"]]
    )
    assert scoped == ["coordinator_core/session/tests/test_x.py::test_a"]
    assert _judged(cwd, scoped)[0] is True


def test_carried_measured_grant_denies_unscoped_and_out_of_scope(carried) -> None:
    cwd = str(carried)
    assert _judged(cwd, [])[0] is False
    assert _judged(cwd, ["coordinator_core/bash_guards/tests"])[0] is False
    assert _judged(cwd, ["coordinator_core/session/tests", "tests/other.py"])[0] is False


def test_carried_grant_whole_suite_command_is_denied_through_check(carried) -> None:
    from coordinator_core.session import grant_scope

    denied = "did not authorize this run"
    assert denied in _reason(_enveloped(guard.check)(_payload(_FULL, carried)))
    assert grant_scope.revoke_tier_u_grant_scope(str(carried)) is True
    assert denied not in _reason(_enveloped(guard.check)(_payload(_FULL, carried)))


def test_wrapped_pytest_positionals_are_found() -> None:
    argv = [["with-suite-mutex", "--", "python", "-m", "pytest", "a/b.py", "-k", "x"]]
    assert guard._command_pytest_positionals(argv) == ["a/b.py"]
    assert guard._command_pytest_positionals([["ls", "a"]]) == []


def test_no_scope_sidecar_leaves_a_live_grant_unnarrowed(carried) -> None:
    from coordinator_core.session import grant_scope

    assert grant_scope.revoke_tier_u_grant_scope(str(carried)) is True
    assert _judged(str(carried), [])[0] is True
    assert _judged(str(carried), ["anything/at/all.py"])[0] is True
    assert guard._tier_u_grant(str(carried))[0] is True


def test_group_em_grant_still_admits_when_the_scope_denies(carried, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suite_grant, "check_group_em_suite_grant", lambda *a, **k: (True, {"k": 1}))
    assert _judged(str(carried), []) == (True, {"k": 1})
