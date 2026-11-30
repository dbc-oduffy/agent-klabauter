"""Unit tests for the shared test-run admission verdict: identity, scope and ceiling legs."""

from __future__ import annotations

import subprocess
import types

import pytest

from coordinator_core.bash_guards import _test_run_admission as adm
from coordinator_core.bash_guards import guard_heavy_command_admission as heavy
from coordinator_core.session import touch_record

SESSION = "sess-A"
TOUCHED = "coordinator_core/bash_guards/tests/test_touched.py"
UNTOUCHED = "coordinator_core/bash_guards/tests/test_other.py"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    return tmp_path


@pytest.fixture(autouse=True)
def healthy_box(monkeypatch):
    """A box with RAM above the floor and no hold."""
    monkeypatch.setattr(heavy, "_read_config", lambda: {"heavy_admission.free_ram_floor_mb": "4096"})
    monkeypatch.setattr(
        heavy, "_read_available", lambda: types.SimpleNamespace(trusted=True, avail_mb=32000, source="t")
    )
    monkeypatch.setattr(heavy, "_read_box_hold", lambda: None)


def _touched(monkeypatch, paths, degraded=False):
    projection = touch_record.TouchProjection(claims={p: object() for p in paths}, degraded=degraded)
    monkeypatch.setattr(touch_record, "project_live_claims", lambda *a, **k: projection)


def _payload(agent_type=None, agent_id="agent-1"):
    p = {"session_id": SESSION}
    if agent_id:
        p["agent_id"] = agent_id
    if agent_type:
        p["agent_type"] = agent_type
    return p


def _verdict(repo, payload, *args, is_subagent=True):
    return adm.test_run_verdict(payload, [["python", "-m", "pytest", *args]], str(repo), is_subagent=is_subagent)


# ------------------------------------------------------------------ identity

@pytest.mark.parametrize("agent_type", [None, "coordinator:reviewer"])
@pytest.mark.parametrize("args", [(TOUCHED,), (TOUCHED + "::test_x",), (), ("tests/",)])
def test_non_test_runner_subagent_is_refused_every_shape(repo, monkeypatch, agent_type, args):
    _touched(monkeypatch, [TOUCHED])
    v = _verdict(repo, _payload(agent_type), *args)
    assert not v.allowed
    assert v.leg == "identity"
    assert "test-runner" in v.remedy


SPECIALIST = adm.EXECUTOR_TYPE


def test_executor_runs_a_scoped_test_file(repo, monkeypatch):
    _touched(monkeypatch, [TOUCHED])
    p = _payload(SPECIALIST)
    assert _verdict(repo, p, TOUCHED, "-q").allowed
    assert _verdict(repo, p, UNTOUCHED).allowed


@pytest.mark.parametrize("args", [(), ("-n", "4", TOUCHED)])
def test_executor_still_refused_a_bare_or_worker_run(repo, monkeypatch, args):
    _touched(monkeypatch, [TOUCHED])
    v = _verdict(repo, _payload(SPECIALIST), *args)
    assert not v.allowed and v.leg == "scope"


def test_workflow_agent_without_agent_type_is_refused(repo, monkeypatch):
    _touched(monkeypatch, [TOUCHED])
    assert _verdict(repo, _payload(None), TOUCHED).leg == "identity"


def test_no_pytest_argv_allows(repo):
    v = adm.test_run_verdict(_payload("coordinator:executor"), [], str(repo), is_subagent=True)
    assert v.allowed and v.leg == ""


# ------------------------------------------------------------------ scope

def test_test_runner_touched_file_and_node_id_allowed(repo, monkeypatch):
    _touched(monkeypatch, [TOUCHED])
    p = _payload(adm.TEST_RUNNER_TYPE)
    assert _verdict(repo, p, TOUCHED).allowed
    assert _verdict(repo, p, TOUCHED + "::test_x", "-q").allowed


def test_test_runner_absolute_path_and_dot_prefix_resolve_to_touched(repo, monkeypatch):
    _touched(monkeypatch, [TOUCHED])
    p = _payload(adm.TEST_RUNNER_TYPE)
    assert _verdict(repo, p, str(repo / TOUCHED)).allowed
    assert _verdict(repo, p, "./" + TOUCHED).allowed


@pytest.mark.parametrize(
    "args",
    [
        ("coordinator_core/bash_guards/tests",),
        (),
        ("-k", "foo"),
        ("-m", "slow"),
        (TOUCHED, "-n", "2"),
        (TOUCHED, "-n2"),
        (TOUCHED, "--numprocesses=auto"),
        (TOUCHED, "-n", "auto"),
    ],
)
def test_test_runner_outside_touched_scope_is_refused(repo, monkeypatch, args):
    _touched(monkeypatch, [TOUCHED])
    v = _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), *args)
    assert not v.allowed
    assert v.leg == "scope"


@pytest.mark.parametrize("args", [(UNTOUCHED,), (TOUCHED, UNTOUCHED)])
def test_test_runner_untouched_target_is_allowed_with_an_advisory(repo, monkeypatch, capsys, args):
    _touched(monkeypatch, [TOUCHED])
    v = _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), *args)
    assert v.allowed
    assert "not in this session's touched test files; scope leg allows" in capsys.readouterr().err


def test_test_runner_n_zero_is_serial_and_allowed(repo, monkeypatch):
    _touched(monkeypatch, [TOUCHED])
    assert _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), TOUCHED, "-n", "0").allowed


def test_touched_non_test_file_is_not_a_touched_test_file(repo, monkeypatch, capsys):
    _touched(monkeypatch, ["coordinator_core/foo.py"])
    v = _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), "coordinator_core/foo.py")
    assert v.allowed
    assert "not in this session's touched test files" in capsys.readouterr().err
    assert _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), "coordinator_core/foo.txt").leg == "scope"


def test_unreadable_touch_record_allows_with_advisory(repo, monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError("gone")

    monkeypatch.setattr(touch_record, "project_live_claims", boom)
    v = _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), UNTOUCHED)
    assert v.allowed
    assert "advisory" in capsys.readouterr().err


def test_degraded_record_allows_a_missing_target_with_advisory(repo, monkeypatch, capsys):
    _touched(monkeypatch, [], degraded=True)
    assert _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), UNTOUCHED).allowed
    assert "degraded" in capsys.readouterr().err


def test_degraded_record_still_refuses_a_directory(repo, monkeypatch):
    _touched(monkeypatch, [], degraded=True)
    assert _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), "tests/").leg == "scope"


def test_scope_leg_does_not_apply_to_the_em(repo, monkeypatch):
    _touched(monkeypatch, [])
    v = _verdict(repo, {"session_id": SESSION}, UNTOUCHED, is_subagent=False)
    assert v.allowed


# ------------------------------------------------------------------ touched_test_files

def test_touched_test_files_keeps_only_test_files(repo, monkeypatch):
    _touched(monkeypatch, [TOUCHED, "coordinator_core/foo.py", "x/y_test.py"])
    got = adm.touched_test_files({"session_id": SESSION}, str(repo))
    assert got == frozenset(adm._key(p) for p in (TOUCHED, "x/y_test.py"))


def test_touched_test_files_empty_without_session_or_on_failure(repo, monkeypatch):
    assert adm.touched_test_files({}, str(repo)) == frozenset()
    monkeypatch.setattr(touch_record, "project_live_claims", lambda *a, **k: 1 / 0)
    assert adm.touched_test_files({"session_id": SESSION}, str(repo)) == frozenset()


# ------------------------------------------------------------------ ceiling

def _low_ram(monkeypatch):
    monkeypatch.setattr(
        heavy, "_read_available", lambda: types.SimpleNamespace(trusted=True, avail_mb=1000, source="t")
    )


def test_low_ram_refuses_touched_test_runner_and_em(repo, monkeypatch):
    _touched(monkeypatch, [TOUCHED])
    _low_ram(monkeypatch)
    runner = _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), TOUCHED)
    em = _verdict(repo, {"session_id": SESSION}, TOUCHED, is_subagent=False)
    for v in (runner, em):
        assert not v.allowed and v.leg == "ceiling"
        assert "1000 MB" in v.fact


def test_hold_by_another_session_refuses(repo, monkeypatch):
    hold = types.SimpleNamespace(set_by_session="other", reason="roll")
    monkeypatch.setattr(heavy, "_read_box_hold", lambda: hold)
    v = _verdict(repo, {"session_id": SESSION}, TOUCHED, is_subagent=False)
    assert v.leg == "ceiling" and "other" in v.fact


def test_own_hold_does_not_refuse(repo, monkeypatch):
    hold = types.SimpleNamespace(set_by_session=SESSION, reason="mine")
    monkeypatch.setattr(heavy, "_read_box_hold", lambda: hold)
    assert _verdict(repo, {"session_id": SESSION}, TOUCHED, is_subagent=False).allowed


def test_untrusted_ram_reading_allows_with_advisory(monkeypatch, capsys):
    monkeypatch.setattr(
        heavy, "_read_available", lambda: types.SimpleNamespace(trusted=False, avail_mb=None, source="x")
    )
    assert adm.over_admit_ceiling({"session_id": SESSION}) is None
    assert "advisory" in capsys.readouterr().err


def test_unreadable_hold_allows_with_advisory(monkeypatch, capsys):
    def boom():
        raise OSError

    monkeypatch.setattr(heavy, "_read_box_hold", boom)
    assert adm.over_admit_ceiling({"session_id": SESSION}) is None
    assert "box-hold" in capsys.readouterr().err


def test_ceiling_only_after_identity_and_scope(repo, monkeypatch):
    _touched(monkeypatch, [TOUCHED])
    _low_ram(monkeypatch)
    assert _verdict(repo, _payload("coordinator:reviewer"), TOUCHED).leg == "identity"
    assert _verdict(repo, _payload(adm.TEST_RUNNER_TYPE)).leg == "scope"
    assert _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), UNTOUCHED).leg == "ceiling"


# ------------------------------------------------------------------ spawns

def test_verdict_spawns_no_process(repo, monkeypatch):
    _touched(monkeypatch, [TOUCHED])
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append(a))
    _verdict(repo, _payload(adm.TEST_RUNNER_TYPE), TOUCHED)
    _verdict(repo, _payload("coordinator:executor"), TOUCHED)
    assert calls == []


# ------------------------------------------------------------------ the clean-overlay leg's own argv

def _leg_argv(tmp_path, targets):
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as leg

    return leg._pytest_argv(tmp_path, tmp_path / "mirror", tmp_path / "bt", targets)


@pytest.mark.parametrize("quote", ["", "'", '"'], ids=["bare", "single-quoted", "double-quoted"])
@pytest.mark.parametrize("suffix", ["", "::test_a"], ids=["file", "node-id"])
def test_clean_overlay_leg_argv_is_admitted(repo, monkeypatch, quote, suffix):
    _touched(monkeypatch, [TOUCHED])
    argv = _leg_argv(repo, [f"{quote}{TOUCHED}{suffix}{quote}", f"{quote}{UNTOUCHED}{quote}"])
    assert adm.test_run_verdict(_payload(adm.TEST_RUNNER_TYPE), [argv], str(repo), is_subagent=True).allowed


@pytest.mark.parametrize("target", ["'notes.txt'", "'tests/'", "notes.txt::t"])
def test_clean_overlay_leg_argv_still_refuses_a_non_py_target(repo, monkeypatch, target):
    _touched(monkeypatch, [TOUCHED])
    v = adm.test_run_verdict(
        _payload(adm.TEST_RUNNER_TYPE), [_leg_argv(repo, [target])], str(repo), is_subagent=True
    )
    assert not v.allowed and v.leg == "scope"


def _entry_denial(repo, tool_name, command):
    from coordinator_core.bash_guards import check_test_suite_invocation as guard

    payload = {
        "tool_name": tool_name,
        "tool_input": {"command": command},
        "cwd": str(repo),
        "agent_type": adm.TEST_RUNNER_TYPE,
        "agent_id": "agent-1",
        "session_id": SESSION,
    }
    result = guard.check(payload)
    text = str(result) if result is not None else ""
    return text if getattr(result, "verdict_kind", "") == "deny" else None


_DRIVE = "D" + ":"
_DRIVE_TEST = _DRIVE + "\\proj\\tests\\test_a.py"


@pytest.mark.parametrize("tool_name", ["Bash", "PowerShell"])
@pytest.mark.parametrize(
    "flag",
    ["", "--basetemp=" + _DRIVE + "\\bt ", "--junitxml=" + _DRIVE + "\\r.xml ", "--rootdir=" + _DRIVE + "\\proj "],
    ids=["bare", "basetemp-eq", "junitxml-eq", "rootdir-eq"],
)
def test_entry_admits_backslash_drive_letter_test_file(repo, monkeypatch, tool_name, flag):
    _touched(monkeypatch, [])
    command = "python -m pytest %s%s" % (flag, _DRIVE_TEST)
    assert _entry_denial(repo, tool_name, command) is None


@pytest.mark.parametrize("tool_name", ["Bash", "PowerShell"])
def test_entry_still_refuses_a_non_file_target_and_names_it(repo, monkeypatch, tool_name):
    _touched(monkeypatch, [])
    denial = _entry_denial(repo, tool_name, "python -m pytest --basetemp=" + _DRIVE + "\\bt notes.txt")
    assert denial is not None and "notes.txt" in denial


def test_entry_still_refuses_a_stray_colon_target(repo, monkeypatch):
    _touched(monkeypatch, [])
    denial = _entry_denial(repo, "PowerShell", "python -m pytest : %s" % _DRIVE_TEST)
    assert denial is not None and "not :" in denial


def test_powershell_tokenizer_keeps_bare_drive_target_whole_and_splits_flag_value():
    from coordinator_core.bash_guards import check_test_suite_invocation as guard
    from coordinator_core.bash_guards._heavy_command_class import _pytest_targets

    ps = guard._Dialect.POWERSHELL
    bare = guard._segment_argvs("python -m pytest " + _DRIVE_TEST, ps)[0]
    assert len([t for t in bare if t.endswith(".py")]) == 1 and ":" not in bare
    flagged = guard._segment_argvs("python -m pytest --basetemp=" + _DRIVE + "\\bt " + _DRIVE_TEST, ps)[0]
    assert ":" in flagged
    assert len(_pytest_targets(flagged[3:])) == 1


_SPLIT_DRIVE_CASES = [
    (["--basetemp", "F", ":", "/scratch/bt"], "space-flag-fwd"),
    (["--basetemp", "F", ":", "\\scratch\\bt"], "space-flag-back"),
    (["--basetemp=F", ":", "/scratch/bt"], "eq-flag-fwd"),
    (["F", ":", "\\scratch\\t_x.py"], "bare-drive-target"),
]


@pytest.mark.parametrize("prefix", [c[0] for c in _SPLIT_DRIVE_CASES], ids=[c[1] for c in _SPLIT_DRIVE_CASES])
def test_split_drive_path_tokens_are_rejoined_not_targets(prefix):
    from coordinator_core.bash_guards._heavy_command_class import _pytest_targets

    args = prefix + [_DRIVE_TEST]
    targets = _pytest_targets(args)
    assert ":" not in targets and "F" not in targets
    if prefix[0] == "F":
        assert targets == ["F" + ":" + "\\scratch\\t_x.py", _DRIVE_TEST]
    else:
        assert targets == [_DRIVE_TEST]


def test_split_drive_rejoin_leaves_a_genuine_stray_colon_a_target():
    from coordinator_core.bash_guards._heavy_command_class import _pytest_targets

    assert ":" in _pytest_targets(["--basetemp", "F", ":", _DRIVE_TEST])
    assert ":" in _pytest_targets([":", _DRIVE_TEST])


def test_clean_overlay_leg_argv_still_refuses_a_bare_run(repo, monkeypatch):
    _touched(monkeypatch, [TOUCHED])
    v = adm.test_run_verdict(_payload(adm.TEST_RUNNER_TYPE), [_leg_argv(repo, [])], str(repo), is_subagent=True)
    assert not v.allowed and v.leg == "scope"
