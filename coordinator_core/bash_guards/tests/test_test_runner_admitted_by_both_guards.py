"""One coordinator:test-runner command, driven through both guards' entry points at default
arguments: a scoped run is admitted by both in whole-file and file::node form, and no deny either
guard renders for the test-runner tells it to dispatch itself.

Spec backlink: coordinator_core/bash_guards/_test_run_admission.py (test_run_verdict, printed_remedy)
"""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards import _heavy_lease_store as leases
from coordinator_core.bash_guards import _test_run_admission as adm
from coordinator_core.bash_guards import check_test_suite_invocation as suite_guard
from coordinator_core.bash_guards import guard_heavy_command_admission as heavy_guard
from coordinator_core.guard_messages.testing import envelope_of

_AGENT_ID = "a0123456789abcdef"
_RUNNER_TYPE = "coordinator:test-runner"
_SELF_DISPATCH = "dispatch coordinator:test-runner"
_FILES = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
_NODES = [
    "tests/test_a.py::test_one",
    "tests/test_a.py::TestK::test_two",
    "tests/test_b.py::test_three",
    "tests/test_b.py::test_four",
    "tests/test_c.py::test_five",
    "tests/test_c.py::TestK::test_six",
    "tests/test_c.py::test_seven",
]
_CONFIGURED_RUNNER = "python3 scripts/run-tests.py --tier fast"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\ntestpaths = [\"tests\"]\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    for name in ("a", "b", "c"):
        (tmp_path / "tests" / ("test_%s.py" % name)).write_text("def test_x():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(adm, "over_admit_ceiling", lambda payload: None)
    monkeypatch.setattr(suite_guard, "resolve_git_root", lambda cwd: str(tmp_path))
    monkeypatch.setattr(suite_guard, "_is_cloud_box", lambda payload: False)
    monkeypatch.setattr(suite_guard, "_mutex_holder", lambda *a, **k: None)
    monkeypatch.setattr(suite_guard, "_configured_test_cmds", lambda root: [])
    monkeypatch.setattr(leases, "leases_dir", lambda: tmp_path / "leases")
    monkeypatch.setattr(heavy_guard, "_deny_log_path", lambda: tmp_path / "would-deny.jsonl")
    monkeypatch.setattr(heavy_guard, "_workflow_runs_of", lambda payload: [])
    monkeypatch.setattr(heavy_guard, "_read_box_hold", lambda: None)
    return tmp_path


def _payload(command: str, repo, *, tool: str = "Bash") -> dict:
    return {
        "tool_name": tool,
        "tool_input": {"command": command},
        "session_id": "sess-both",
        "cwd": str(repo),
        "agent_id": _AGENT_ID,
        "agent_type": _RUNNER_TYPE,
    }


def _both(command: str, repo):
    payload = _payload(command, repo)
    return {
        "check-test-suite-invocation": envelope_of(suite_guard.check(dict(payload))),
        "guard-heavy-command-admission": envelope_of(heavy_guard.check(dict(payload))),
    }


def _is_deny(envelope) -> bool:
    if envelope is None:
        return False
    return envelope.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def _reason(envelope) -> str:
    return envelope["hookSpecificOutput"]["permissionDecisionReason"]


_ADMITTED_FORMS = {
    "whole-files": "python -m pytest " + " ".join(_FILES),
    "whole-files-quiet": "python3 -m pytest -q --tb=short " + " ".join(_FILES),
    "seven-node-ids": "python -m pytest " + " ".join(_NODES),
    "seven-node-ids-quiet": "python -m pytest -q -x " + " ".join(_NODES),
    "whole-files-value-flag": "python -m pytest --cache-dir /tmp/rc-cache " + " ".join(_FILES),
    "seven-node-ids-value-flag": "python -m pytest --html /tmp/rc.html --alluredir /tmp/rc-allure " + " ".join(_NODES),
    "serial-worker-flag": "python -m pytest -n 0 " + " ".join(_FILES),
}


@pytest.mark.parametrize("form", sorted(_ADMITTED_FORMS))
def test_a_scoped_test_runner_run_is_admitted_by_both_guards(repo, form) -> None:
    verdicts = _both(_ADMITTED_FORMS[form], repo)
    assert {guard: _is_deny(env) for guard, env in verdicts.items()} == {
        "check-test-suite-invocation": False,
        "guard-heavy-command-admission": False,
    }


_REFUSED_FORMS = {
    "bare-run": "python -m pytest",
    "directory": "python -m pytest tests",
    "selection-only": "python -m pytest -k foo",
    "workers": "python -m pytest -n 4 " + " ".join(_FILES),
    "too-many-files": "python -m pytest " + " ".join("tests/test_f%d.py" % i for i in range(13)),
}


@pytest.mark.parametrize("form", sorted(_REFUSED_FORMS))
def test_an_unscoped_test_runner_run_is_still_refused_by_both_guards(repo, form) -> None:
    verdicts = _both(_REFUSED_FORMS[form], repo)
    assert {guard: _is_deny(env) for guard, env in verdicts.items()} == {
        "check-test-suite-invocation": True,
        "guard-heavy-command-admission": True,
    }


@pytest.mark.parametrize("form", sorted(_REFUSED_FORMS))
def test_no_deny_for_a_test_runner_tells_it_to_dispatch_itself(repo, form) -> None:
    for guard, envelope in _both(_REFUSED_FORMS[form], repo).items():
        assert _SELF_DISPATCH not in _reason(envelope), guard


def _configure_runner(monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", _CONFIGURED_RUNNER)
    monkeypatch.setattr(
        suite_guard, "_configured_test_cmds",
        lambda root: [suite_guard.ConfiguredCmd("fast_test_cmd", _CONFIGURED_RUNNER, 0)],
    )


def test_a_bare_configured_runner_deny_for_a_test_runner_does_not_name_itself(repo, monkeypatch) -> None:
    _configure_runner(monkeypatch)
    envelope = envelope_of(suite_guard.check(_payload(_CONFIGURED_RUNNER, repo)))
    assert _is_deny(envelope)
    assert _SELF_DISPATCH not in _reason(envelope)


@pytest.mark.parametrize("tail", [" ".join(_FILES), " ".join(_NODES)])
def test_named_files_on_a_runner_with_its_own_value_flag_are_a_named_run(repo, monkeypatch, tail) -> None:
    _configure_runner(monkeypatch)
    envelope = envelope_of(suite_guard.check(_payload("%s %s" % (_CONFIGURED_RUNNER, tail), repo)))
    assert not _is_deny(envelope)


def test_the_non_test_runner_remedy_still_names_the_dispatch() -> None:
    assert _SELF_DISPATCH in adm.printed_remedy("scope-refusal")
    assert _SELF_DISPATCH not in adm.printed_remedy("scope-refusal", caller=_RUNNER_TYPE)
    assert _SELF_DISPATCH not in adm.printed_remedy("subagent-suite", caller="coordinator:executor")
