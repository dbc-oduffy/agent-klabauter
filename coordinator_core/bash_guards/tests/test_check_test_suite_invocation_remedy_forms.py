"""check() accepts every command form the suite guard's denial text prints, for the caller it is
printed to, and still refuses the shapes those remedies are the alternative to.

Spec backlink: coordinator_core/bash_guards/check_test_suite_invocation.py (REMEDY_FORMS, check)
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.bash_guards import _test_run_admission as adm
from coordinator_core.testing import git_setup
from coordinator_core.bash_guards import check_test_suite_invocation as guard
from coordinator_core.session import core as session_core
from coordinator_core.session import grant as grant_module
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.win_portability import no_console_passthrough_kwargs

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SID = "s-remedy-forms"
_AGENT_ID = "a0123456789abcdef"
_REL_FILE = "coordinator_core/bash_guards/tests/test_touched_case.py"
_TEST = "test_case"
_FULL_SUITE = "python3 -m pytest -q"

_FIELDS = {
    "file": _REL_FILE,
    "test": _TEST,
    "target": "%s::%s" % (_REL_FILE, _TEST),
    "keyword": "behaviour_changed",
    "timeout": "",
}
_COMMANDS = {
    "wrapper-required": _FULL_SUITE,
    "ceiling-retry": "python -m pytest %s::%s" % (_REL_FILE, _TEST),
}


def _git(cwd: Path, *args: str) -> None:
    git_setup.run(["git", *args], cwd=cwd, check=True, **no_console_passthrough_kwargs())


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A tmp repo with one test file, a live Tier-U grant, a free mutex and a healthy ceiling."""
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "README.md").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")
    test_file = tmp_path / _REL_FILE
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def %s():\n    assert True\n" % _TEST, encoding="utf-8")

    monkeypatch.setenv("COORDINATOR_SESSION_ID", _SID)
    monkeypatch.delenv(guard._OVERRIDE_ENV_VAR, raising=False)
    monkeypatch.setattr(guard, "_is_cloud_box", lambda payload: False)
    monkeypatch.setattr(guard, "_mutex_holder", lambda *a, **k: None)
    monkeypatch.setattr(adm, "over_admit_ceiling", lambda payload: None)

    sdir = hub_for_common(tmp_path / ".git") / _SID
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "meta.json").write_text(
        '{"pid": "999", "last_activity": "%s"}' % session_core.now_iso(), encoding="utf-8"
    )
    assert grant_module.write_tier_u_grant(
        "pm", "yes, run the full suite", session_id=_SID, cwd=str(tmp_path)
    )
    return tmp_path


def _payload(command, cwd, caller):
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": _SID,
        "cwd": str(cwd),
    }
    if caller != adm.EM_CALLER:
        payload["agent_id"] = _AGENT_ID
        payload["agent_type"] = caller
    return payload


def _is_deny(result) -> bool:
    return result is not None and result.verdict_kind == "deny"


def _fields_for(leg: str) -> dict:
    fields = dict(_FIELDS)
    if leg in _COMMANDS:
        fields["command"] = _COMMANDS[leg]
    return fields


@pytest.mark.parametrize("form", adm.REMEDY_FORMS, ids=lambda f: f.leg)
def test_every_remedy_form_is_allowed_for_the_caller_it_is_printed_to(box, form):
    command = adm.render_remedy(form.leg, **_fields_for(form.leg))
    result = guard.check(_payload(command, box, form.addressed_caller))
    if form.addressed_caller == adm.EM_CALLER:
        assert result is None, command
    else:
        assert not _is_deny(result), "%s: %s" % (command, getattr(result, "summary", ""))


def test_the_guard_re_exports_the_table_its_denial_text_is_rendered_from():
    assert guard.REMEDY_FORMS is adm.REMEDY_FORMS


def test_a_held_mutex_still_admits_the_wait_remedy_it_prints(box, monkeypatch):
    monkeypatch.setattr(
        guard, "_mutex_holder",
        lambda *a, **k: {"pid": 4242, "owner": "other", "started_at": "2026-11-28T10:00:00Z", "cmd": _FULL_SUITE},
    )
    command = adm.render_remedy("mutex-wait") + " -- " + _FULL_SUITE
    assert guard.check(_payload(command, box, adm.EM_CALLER)) is None


def _builder_outputs() -> dict:
    return {
        "subagent-suite": guard._deny_reason_subagent("the suite", "pytest"),
        "subagent-directory-file": guard._deny_reason_subagent_directory(
            ["coordinator_core"], "pytest coordinator_core", [_REL_FILE]
        ),
        "wrapper-required": guard._deny_reason_wrapper_required("the suite", _FULL_SUITE),
        "mutex-wait": guard._deny_reason_mutex("the suite", "pytest", {}),
        "scoped-alternative-file": guard._deny_reason_grant("the suite", "pytest"),
        "scope-refusal": adm._REMEDY,
    }


def test_each_deny_builder_prints_its_remedy_from_the_table():
    out = _builder_outputs()
    assert adm.printed_remedy("subagent-suite") in out["subagent-suite"]
    assert adm.printed_remedy("subagent-directory-file", file=_REL_FILE) in out["subagent-directory-file"]
    empty_dir = guard._deny_reason_subagent_directory(["coordinator_core"], "pytest coordinator_core", [])
    assert adm.printed_remedy("subagent-directory-file") in empty_dir
    assert adm.printed_remedy("subagent-directory-node", test="test_the_case_you_changed") in empty_dir
    assert adm.printed_remedy("wrapper-required", command=_FULL_SUITE) in out["wrapper-required"]
    assert adm.printed_remedy("mutex-wait") in out["mutex-wait"]
    for text in (out["mutex-wait"], out["scoped-alternative-file"]):
        for leg in ("scoped-alternative-file", "scoped-alternative-node", "scoped-alternative-keyword"):
            assert adm.printed_remedy(leg) in text
    assert out["scope-refusal"] == adm.printed_remedy("scope-refusal")


def test_the_offers_a_refusal_attaches_are_rendered_from_the_table(box, monkeypatch):
    identity = guard.check(_payload("pytest", box, "coordinator:staff-eng"))
    assert identity.members[0].template == adm.printed_remedy("scoped-run-offer")
    monkeypatch.setattr(adm, "over_admit_ceiling", lambda payload: "0 MB available, below the floor")
    ceiling = guard.check(_payload(_COMMANDS["ceiling-retry"], box, adm.TEST_RUNNER_TYPE))
    assert _is_deny(ceiling)
    assert ceiling.members[0].template == adm.printed_remedy("scoped-run-offer")
    assert "retry once the box recovers" in ceiling.summary


def test_every_table_leg_is_printed_by_a_builder_or_an_attached_offer():
    empty_dir = guard._deny_reason_subagent_directory(["coordinator_core"], "pytest coordinator_core", [])
    text = "\n".join(list(_builder_outputs().values()) + [empty_dir])
    attached_offers = {"scoped-run-offer", "ceiling-retry"}
    unprinted = {
        f.leg
        for f in adm.REMEDY_FORMS
        if adm.printed_remedy(f.leg, **({"command": _FULL_SUITE} if f.leg == "wrapper-required" else {}))
        not in text
    }
    assert unprinted == attached_offers


_A8BCE7_NODE = "python -m pytest %s::%s" % (_REL_FILE, _TEST)


def _spellings(box: Path):
    """(label, cwd, command) spellings of the a8bce7 node-id run."""
    native = str(box)
    posix = box.as_posix()
    return [
        ("native-cwd", native, _A8BCE7_NODE),
        ("posix-cwd", posix, _A8BCE7_NODE),
        ("posix-cwd-absolute-target", posix, "python -m pytest %s/%s::%s" % (posix, _REL_FILE, _TEST)),
        ("native-cwd-absolute-target", native, "python -m pytest %s::%s" % (box / _REL_FILE, _TEST)),
        ("foreign-drive-target", native, "python -m pytest D:\\work\\repo\\tests\\test_a.py::test_a"),
        ("foreign-posix-drive-target", posix, "python -m pytest D:/work/repo/tests/test_a.py::test_a"),
        ("flags-before-node", native, "python -m pytest -rfE -x %s::%s" % (_REL_FILE, _TEST)),
    ]


@pytest.mark.parametrize("index", range(7), ids=[
    "native-cwd", "posix-cwd", "posix-cwd-absolute-target", "native-cwd-absolute-target",
    "foreign-drive-target", "foreign-posix-drive-target", "flags-before-node",
])
def test_a8bce7_test_runner_node_id_run_is_allowed(box, index):
    label, cwd, command = _spellings(box)[index]
    result = guard.check(_payload(command, cwd, adm.TEST_RUNNER_TYPE))
    assert not _is_deny(result), "%s: %s" % (label, getattr(result, "summary", ""))


@pytest.mark.parametrize("agent_type", [adm.TEST_RUNNER_TYPE, adm.EXECUTOR_TYPE])
def test_a8bce7_node_id_run_is_allowed_for_both_scoped_run_types(box, agent_type):
    assert not _is_deny(guard.check(_payload(_A8BCE7_NODE, box, agent_type)))


@pytest.mark.parametrize(
    "command",
    [
        "python -m pytest",
        "pytest",
        "python -m pytest -n 4 %s::%s" % (_REL_FILE, _TEST),
        "python -m pytest -n auto %s" % _REL_FILE,
        "python -m pytest coordinator_core/bash_guards/tests/",
        "python -m pytest -n 2",
    ],
    ids=["bare-python-m", "bare", "workers-node", "workers-auto-file", "directory", "workers-bare"],
)
@pytest.mark.parametrize("agent_type", [adm.TEST_RUNNER_TYPE, adm.EXECUTOR_TYPE])
def test_bare_directory_and_worker_subagent_runs_stay_denied(box, command, agent_type):
    assert _is_deny(guard.check(_payload(command, box, agent_type)))


@pytest.mark.parametrize("agent_type", ["coordinator:staff-eng", "coordinator:code-reviewer"])
def test_a_node_id_run_by_another_subagent_type_is_denied_on_the_identity_leg(box, agent_type):
    result = guard.check(_payload(_A8BCE7_NODE, box, agent_type))
    assert _is_deny(result)
    assert "only coordinator:test-runner runs pytest in a subagent" in result.summary
